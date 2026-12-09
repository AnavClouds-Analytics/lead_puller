"""MillionVerifier: checks whether a guessed email address really exists, for a tiny fraction of a Seamless credit.

Fails safe everywhere: only a clear "ok" counts as valid. A timeout, an error, an unknown answer or a missing key
is "not valid", so the person is simply paid for in Seamless as before. Answers are cached, so the same address
is never paid for twice within GUESS_CACHE_DAYS.
"""
import json
import threading
import time

import httpx

from . import db
from .config import cfg

TRANSPORT = None       # tests swap in a fake
NOW = time.time

RESULTS = ("ok", "catch_all", "unknown", "invalid", "disposable", "error")
CHARGED = ("ok", "invalid", "disposable")     # MillionVerifier doesn't charge API checks for catch-all / unknown
_REFRESH_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()       # 2.8.4: parallel checks update the pause state one at a time


class VerifierError(Exception):
    pass


def _row():
    return db.q1("SELECT * FROM verifier WHERE id=1")


def key():
    r = _row()
    if r and r["api_key"]:
        return r["api_key"]
    return cfg.MILLIONVERIFIER_API_KEY or ""


def status():
    """For the Accounts page (the key is shown as its last 4 characters only)."""
    r = _row() or {}
    k = key()
    return {"has_key": bool(k), "key": ("•••• " + k[-4:]) if k else "", "from_env": bool(k) and not r.get("api_key"),
            "enabled": bool(r.get("enabled", 1)), "credits": r.get("credits"), "credits_at": r.get("credits_at"),
            "credit_types": _parts(r), "pause_reason": r.get("pause_reason") or "",
            "last_error": r.get("last_error"), "paused_until": r.get("paused_until") or 0,
            "guessing_on": cfg.EMAIL_GUESSING,
            "used_this_month": db.q1("SELECT COUNT(*) n FROM verify_log WHERE cached=0 AND at>=?",
                                     (db.month_start(),))["n"]}


def _ensure():
    if not _row():
        db.x("INSERT OR IGNORE INTO verifier(id, enabled) VALUES(1, 1)")


def _client():
    return httpx.Client(transport=TRANSPORT, timeout=httpx.Timeout(cfg.GUESS_TIMEOUT_SECONDS + 5, connect=10))


def _parts(r):
    try:
        return json.loads(r.get("credits_json") or "null")
    except (ValueError, TypeError):
        return None


def _num(v):
    try:
        return max(0, int(float(v or 0)))
    except (TypeError, ValueError):
        return 0


def usable(body):
    """2.8.4: MillionVerifier keeps credits in up to three types (credits, bulk_credits, renewing_credits). Before
    2.8.4 only 'credits' was read, so an account whose credits sit in another type showed 1 and guessing stopped.
    Usable = the larger of 'credits' and the other two together (never added twice if 'credits' is already the
    total). Returns (usable, {type: number})."""
    c, b, r = _num(body.get("credits")), _num(body.get("bulk_credits")), _num(body.get("renewing_credits"))
    parts = {"credits": c, "bulk_credits": b, "renewing_credits": r}
    return max(c, b + r), parts


def fetch_balance(api_key):
    """Free call: (checks left, {type: number}) on this key. Raises VerifierError if the key isn't accepted."""
    try:
        with _client() as c:
            r = c.get(cfg.MILLIONVERIFIER_BASE_URL.rstrip("/") + "/credits", params={"api": api_key})
    except httpx.HTTPError as e:
        raise VerifierError(f"MillionVerifier didn't answer ({type(e).__name__}). Try again in a minute.")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or body.get("error") or "credits" not in body:
        why = body.get("error") or f"HTTP {r.status_code}"
        raise VerifierError(f"MillionVerifier didn't accept this key ({why}).")
    return usable(body)


def fetch_credits(api_key):
    return fetch_balance(api_key)[0]


def set_key(api_key):
    api_key = (api_key or "").strip()
    if len(api_key) < 8:
        raise VerifierError("Paste the MillionVerifier API key (MillionVerifier → API).")
    credits, parts = fetch_balance(api_key)           # a key MillionVerifier doesn't accept is never saved
    _ensure()
    db.x("UPDATE verifier SET api_key=?, credits=?, credits_json=?, credits_at=?, last_error=NULL, errors_in_row=0, "
         "paused_until=0, pause_reason=NULL WHERE id=1", (api_key, credits, json.dumps(parts), NOW()))
    return status()


def remove_key():
    _ensure()
    db.x("UPDATE verifier SET api_key=NULL, credits=NULL, credits_json=NULL, credits_at=NULL, last_error=NULL, "
         "paused_until=0, pause_reason=NULL, errors_in_row=0 WHERE id=1")


def set_enabled(on):
    _ensure()
    db.x("UPDATE verifier SET enabled=?" + (", paused_until=0, pause_reason=NULL, errors_in_row=0" if on else "") +
         " WHERE id=1", (1 if on else 0,))


def refresh_credits():
    k = key()
    if not k:
        raise VerifierError("No MillionVerifier key yet.")
    _ensure()
    try:
        credits, parts = fetch_balance(k)
    except VerifierError as e:
        db.x("UPDATE verifier SET last_error=? WHERE id=1", (str(e),))
        raise
    with _STATE_LOCK:
        return _store_balance(credits, parts)


def _store_balance(credits, parts):
    r = _row() or {}
    extra = ""
    if r.get("pause_reason") == "credits" and credits >= max(1, cfg.GUESS_MIN_CHECKS_LEFT) and \
            credits > int(db.get_meta("mv_refused_balance", 0) or 0):
        extra = ", paused_until=0, pause_reason=NULL"      # topped up since it said "no credits": guess again
    db.x("UPDATE verifier SET credits=?, credits_json=?, credits_at=?, last_error=NULL" + extra + " WHERE id=1",
         (credits, json.dumps(parts), NOW()))
    return credits


def maybe_refresh():
    """2.8.4: a free balance check when the last one is older than VERIFIER_REFRESH_MINUTES (or sooner when the
    balance looks too low to guess). Never raises; one call at a time."""
    if not key() or not cfg.EMAIL_GUESSING:
        return False
    r = _row() or {}
    age = NOW() - (r.get("credits_at") or 0)
    low = (r.get("credits") is not None and r["credits"] < cfg.GUESS_MIN_CHECKS_LEFT) or \
        (r.get("pause_reason") == "credits" and (r.get("paused_until") or 0) > NOW())
    if age < max(1, cfg.VERIFIER_REFRESH_MINUTES) * 60 and not (low and age >= 60):
        return False
    if not _REFRESH_LOCK.acquire(blocking=False):
        return False
    try:
        refresh_credits()
        return True
    except VerifierError:
        return False
    finally:
        _REFRESH_LOCK.release()


def ready():
    """(True, None) if guesses can be checked right now, else (False, why). Never raises."""
    if not cfg.EMAIL_GUESSING:
        return False, "Email guessing is off (EMAIL_GUESSING=0 in .env)."
    r = _row() or {}
    if not key():
        return False, "No MillionVerifier key (add it on the Accounts page)."
    if not r.get("enabled", 1):
        return False, "Email guessing is switched off on the Accounts page."
    if (r.get("paused_until") or 0) > NOW():
        if r.get("pause_reason") == "credits":
            return False, ("MillionVerifier refused a check for lack of credits; guessing is retried after the next "
                           "balance check shows credits.")
        return False, "MillionVerifier had errors; guessing resumes by itself shortly."
    if r.get("credits") is not None and r["credits"] < cfg.GUESS_MIN_CHECKS_LEFT:
        return False, f"MillionVerifier has fewer than {cfg.GUESS_MIN_CHECKS_LEFT} checks left (GUESS_MIN_CHECKS_LEFT)."
    return True, None


def _cached(email):
    since = NOW() - cfg.GUESS_CACHE_DAYS * 86400
    r = db.q1("SELECT result FROM verify_log WHERE email=? AND at>=? AND result IN ('ok','catch_all','invalid',"
              "'disposable') ORDER BY id DESC LIMIT 1", (email, since))
    return r["result"] if r else None


def _error(msg, pull_id, contact_id, email):
    with _STATE_LOCK:
        return _error_locked(msg, pull_id, contact_id, email)


def _error_locked(msg, pull_id, contact_id, email):
    _ensure()
    r = _row()
    n = (r["errors_in_row"] or 0) + 1
    pause = NOW() + 1800 if n >= cfg.GUESS_ERRORS_PAUSE else (r["paused_until"] or 0)
    reason = "errors" if pause > NOW() and pause != (r["paused_until"] or 0) else r["pause_reason"]
    if r["pause_reason"] == "credits" and (r["paused_until"] or 0) > NOW():
        pause, reason = r["paused_until"], "credits"   # 2.8.4: out of credits stays "out of credits" (no waiting)
    db.x("UPDATE verifier SET errors_in_row=?, last_error=?, paused_until=?, pause_reason=? WHERE id=1",
         (n, msg, pause, reason))
    db.x("INSERT INTO verify_log(at,pull_id,contact_id,email,result,note) VALUES(?,?,?,?,?,?)",
         (NOW(), pull_id, contact_id, email, "error", msg[:200]))
    return "error"


def _no_credits(msg, pull_id, contact_id, email):
    """2.8.4: MillionVerifier really refused a check for lack of credits. Guessing stops until a balance check shows
    more than it had when it refused (a top-up), or guessing is turned off and on, at most 6 hours. So a big balance
    in a credit type it won't use for checks can't switch guessing back on again and again."""
    r = _row() or {}
    if not (r.get("pause_reason") == "credits" and (r.get("paused_until") or 0) > NOW()):
        db.set_meta("mv_refused_balance", max(usable(_parts(r) or {})[0], int(r.get("credits") or 0)))
        db.x("UPDATE verifier SET credits=0, credits_at=?, paused_until=?, pause_reason='credits' WHERE id=1",
             (NOW(), NOW() + 6 * 3600))
    return _error(f"MillionVerifier: {msg}", pull_id, contact_id, email)


def check(email, pull_id=None, contact_id=None):
    """'ok' | 'catch_all' | 'invalid' | 'disposable' | 'unknown' | 'error'. Only 'ok' is ever treated as valid."""
    email = db.norm_email(email)
    if not email:
        return "invalid"
    hit = _cached(email)
    if hit:
        db.x("INSERT INTO verify_log(at,pull_id,contact_id,email,result,cached) VALUES(?,?,?,?,?,1)",
             (NOW(), pull_id, contact_id, email, hit))
        return hit
    ok, why = ready()
    if not ok:
        return "error"
    timeout = max(2, min(60, cfg.GUESS_TIMEOUT_SECONDS))
    try:
        with _client() as c:
            r = c.get(cfg.MILLIONVERIFIER_BASE_URL.rstrip("/") + "/",
                      params={"api": key(), "email": email, "timeout": timeout})
    except httpx.HTTPError as e:
        return _error(f"MillionVerifier didn't answer ({type(e).__name__})", pull_id, contact_id, email)
    try:
        body = r.json()
    except ValueError:
        return _error(f"MillionVerifier sent an unreadable answer (HTTP {r.status_code})", pull_id, contact_id, email)
    if r.status_code != 200 or body.get("error"):
        msg = str(body.get("error") or f"HTTP {r.status_code}")
        if "credit" in msg.lower():
            with _STATE_LOCK:
                return _no_credits(msg, pull_id, contact_id, email)
        return _error(f"MillionVerifier: {msg}", pull_id, contact_id, email)
    result = str(body.get("result") or "").strip().lower().replace("-", "_")
    if result not in RESULTS:
        result = "unknown"
    if result == "ok" and str(body.get("resultcode", 1)) not in ("1", "1.0"):
        result = "unknown"                      # mixed signals: never treat as valid
    credits = body.get("credits")      # kept in the log only: it is not the account's whole balance (2.8.4)
    _ensure()
    # 2.8.4: count the check off the balance Lead Puller knows; the real one is re-read every few minutes
    spent = 1 if result in CHARGED else 0
    db.x("UPDATE verifier SET errors_in_row=0, last_error=NULL, credits=CASE WHEN credits IS NULL THEN NULL "
         "ELSE MAX(0, credits-?) END WHERE id=1", (spent,))
    db.x("INSERT INTO verify_log(at,pull_id,contact_id,email,result,credits_after) VALUES(?,?,?,?,?,?)",
         (NOW(), pull_id, contact_id, email, result, credits))
    return result
