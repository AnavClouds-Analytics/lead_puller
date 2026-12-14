"""Prospeo (2.9): the second source after Seamless.

- Email lookups: people Seamless had no usable email for are looked up in Prospeo (POST /bulk-enrich-person, up to
  50 a call, answered at once) by first + last name and company website, their LinkedIn profile, or the person_id
  Prospeo's own search gave.
- People search: on company lists, companies Seamless had nobody (or too few people) at are searched in Prospeo's
  database (POST /search-person) with your job titles and countries; those people then get an email lookup.

Credits (Prospeo's own rules): 1 credit per VERIFIED email returned; nothing when none is found; nothing for the same
person again within 90 days; 1 credit per search page (up to 25 people) that returns at least one person, nothing
for an empty page or the same page again within 30 days. Lead Puller always asks with only_verified_email=true and
NEVER asks for mobile numbers: enrich_mobile is hard-coded false and only_verified_mobile is never sent (a mobile
costs 10 credits a person). What Prospeo charged (its total_cost) is logged in prospeo_log, apart from the Seamless
ledger, so both sets of books stay exact.

Fails safe: only a revealed, VERIFIED email at the person's own company website, not already somebody else's, is
used. Errors, rate limits and unreadable answers never become an email. The on/off switches live on the Accounts
page (database), not in .env; the limits (credits per pull, pages per search...) are .env settings.
"""
import json
import re
import time

import httpx

from . import db
from .config import cfg

TRANSPORT = None       # tests swap in a fake
NOW = time.time
NEVER_MOBILE = {"enrich_mobile": False}          # 2.9: phone lookups are never requested, whatever any setting says


class ProspeoError(Exception):
    pass


# ---------------------------------------------------------------- key, switches, status
def _row():
    return db.q1("SELECT * FROM prospeo WHERE id=1")


def _ensure():
    if not _row():
        db.x("INSERT OR IGNORE INTO prospeo(id, enabled) VALUES(1, 1)")


def key():
    r = _row()
    if r and r["api_key"]:
        return r["api_key"]
    return cfg.PROSPEO_API_KEY or ""


def _client(timeout=None):
    t = timeout or max(5, min(120, cfg.PROSPEO_TIMEOUT_SECONDS))
    return httpx.Client(transport=TRANSPORT, timeout=httpx.Timeout(t, connect=10))


def _url(path):
    return cfg.PROSPEO_BASE_URL.rstrip("/") + path


def _headers(k=None):
    return {"X-KEY": k or key(), "Content-Type": "application/json"}


def _clean_key(raw):
    k = "".join(ch for ch in (raw or "") if ch.isprintable() and not ch.isspace())
    return k.strip("'\"`")


def _json(r):
    try:
        return r.json()
    except ValueError:
        return None


def _code(body):
    if not isinstance(body, dict):
        return ""
    return str(body.get("error_code") or body.get("code") or body.get("message") or "")


def _sample(kind, status, body):
    """The last answer of each kind (shortened, emails hidden), so a field under an unexpected name can be seen on
    the Accounts page."""
    try:
        txt = json.dumps(body)[:4000]
    except (TypeError, ValueError):
        txt = str(body)[:4000]
    txt = re.sub(r"([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@", r"\1…@", txt)
    s = db.get_meta("prospeo_samples") or {}
    s[kind] = {"at": NOW(), "http": status, "body": txt}
    db.set_meta("prospeo_samples", s)


def _account(api_key=None):
    """GET /account-information (free). Returns the 'response' dict; raises ProspeoError if the key isn't accepted."""
    try:
        with _client(20) as c:
            r = c.get(_url("/account-information"), headers=_headers(api_key))
    except httpx.HTTPError as e:
        raise ProspeoError(f"Prospeo didn't answer ({type(e).__name__}). Try again in a minute.")
    body = _json(r)
    _sample("account", r.status_code, body)
    if r.status_code == 429:
        return {}
    if r.status_code != 200 or not isinstance(body, dict) or body.get("error"):
        code = _code(body)
        if "INVALID_API_KEY" in code or r.status_code in (401, 403):
            raise ProspeoError("Prospeo didn't accept this API key (Prospeo → API → your key).")
        raise ProspeoError(f"Prospeo didn't accept this API key ({code or 'HTTP ' + str(r.status_code)}).")
    return body.get("response") if isinstance(body.get("response"), dict) else {}


def set_key(api_key):
    api_key = _clean_key(api_key)
    if len(api_key) < 8:
        raise ProspeoError("Paste the Prospeo API key (Prospeo → API).")
    info = _account(api_key)                       # a key Prospeo doesn't accept is never saved
    _ensure()
    db.x("UPDATE prospeo SET api_key=?, last_error=NULL, errors_in_row=0, paused_until=0, pause_reason=NULL WHERE id=1",
         (api_key,))
    _store_account(info)
    return status()


def remove_key():
    _ensure()
    db.x("UPDATE prospeo SET api_key=NULL, credits=NULL, credits_at=NULL, plan=NULL, last_error=NULL WHERE id=1")


def set_enabled(on):
    _ensure()
    db.x("UPDATE prospeo SET enabled=? WHERE id=1", (1 if on else 0,))
    if on:                                  # switching it on clears an old note; a real problem shows again by itself
        db.x("UPDATE prospeo SET last_error=NULL, errors_in_row=0 WHERE id=1")


def set_search(on):
    _ensure()
    db.x("UPDATE prospeo SET search_on=? WHERE id=1", (1 if on else 0,))


def _store_account(info):
    if not isinstance(info, dict) or not info:
        return
    n = info.get("remaining_credits")
    try:
        n = int(float(n)) if n is not None else None
    except (TypeError, ValueError):
        n = None
    _ensure()
    db.x("UPDATE prospeo SET credits=COALESCE(?, credits), credits_at=?, plan=COALESCE(?, plan) WHERE id=1",
         (n, NOW(), str(info.get("current_plan") or "") or None))


def refresh_credits(quiet=False):
    if not key():
        if quiet:
            return None
        raise ProspeoError("No Prospeo key yet.")
    try:
        info = _account()
    except ProspeoError:
        if quiet:
            return None
        raise
    _store_account(info)
    return (_row() or {}).get("credits")


def used_this_month():
    return int(db.q1("SELECT COALESCE(SUM(cost),0) s FROM prospeo_log WHERE at>=?", (db.month_start(),))["s"])


def status():
    r = _row() or {}
    k = key()
    paused = (r.get("paused_until") or 0) > NOW()
    return {"has_key": bool(k), "key": ("•••• " + k[-4:]) if k else "", "from_env": bool(k) and not r.get("api_key"),
            "enabled": bool(r.get("enabled", 1)), "search_on": bool(r.get("search_on", 1)),
            "credits": r.get("credits"), "credits_at": r.get("credits_at"), "plan": r.get("plan"),
            "last_error": r.get("last_error"), "paused_until": r.get("paused_until") or 0,
            "pause_reason": r.get("pause_reason") if paused else None, "used_this_month": used_this_month(),
            "cap": cfg.PROSPEO_MAX_CREDITS_PER_PULL, "min_left": cfg.PROSPEO_MIN_CREDITS_LEFT,
            "samples": db.get_meta("prospeo_samples") or {}}


def ready():
    """(True, None) if Prospeo can be asked right now, else (False, why). Never raises."""
    r = _row() or {}
    if not key():
        return False, "No Prospeo key (add it on the Accounts page)."
    if not r.get("enabled", 1):
        return False, "Prospeo is switched off on the Accounts page."
    if (r.get("paused_until") or 0) > NOW():
        return False, r.get("pause_reason") or "Prospeo had errors; it's asked again by itself shortly."
    if r.get("credits") is not None and r["credits"] < max(1, cfg.PROSPEO_MIN_CREDITS_LEFT):
        return False, f"Prospeo has fewer than {cfg.PROSPEO_MIN_CREDITS_LEFT} credits left (PROSPEO_MIN_CREDITS_LEFT)."
    return True, None


def coming():
    """True if Prospeo can be asked now, or is only waiting out its rate limit (back within two minutes)."""
    if ready()[0]:
        return True
    r = _row() or {}
    return bool(key()) and bool(r.get("enabled", 1)) and "slow down" in (r.get("pause_reason") or "") \
        and (r.get("paused_until") or 0) - NOW() <= 120 and not (r.get("credits") is not None and
                                                                  r["credits"] < max(1, cfg.PROSPEO_MIN_CREDITS_LEFT))


def search_ready():
    ok, why = ready()
    if not ok:
        return ok, why
    if not (_row() or {}).get("search_on", 1):
        return False, "Prospeo's company search is switched off on the Accounts page."
    return True, None


def spent(pull_id):
    return int(db.q1("SELECT COALESCE(SUM(cost),0) s FROM prospeo_log WHERE pull_id=?", (pull_id,))["s"])


def room(pull_id):
    cap = cfg.PROSPEO_MAX_CREDITS_PER_PULL
    if not cap:
        return None
    return max(0, cap - spent(pull_id))


def _error(msg):
    _ensure()
    r = _row()
    n = (r["errors_in_row"] or 0) + 1
    pause = NOW() + 1800 if n >= max(1, cfg.PROSPEO_ERRORS_PAUSE) else (r["paused_until"] or 0)
    db.x("UPDATE prospeo SET errors_in_row=?, last_error=?, paused_until=?, pause_reason=? WHERE id=1",
         (n, msg[:300], pause, "Prospeo had errors; it's asked again by itself in 30 minutes." if pause > NOW() else None))


def _ok():
    _ensure()
    db.x("UPDATE prospeo SET errors_in_row=0, last_error=NULL WHERE id=1")


def _slow_down(seconds=60):
    """A 429: wait, never an error; nobody is given up on."""
    _ensure()
    db.x("UPDATE prospeo SET paused_until=?, pause_reason=?, last_error=NULL WHERE id=1",
         (NOW() + seconds, "Prospeo asked Lead Puller to slow down (rate limit); waiting a minute."))


def _no_credits():
    _ensure()
    db.x("UPDATE prospeo SET credits=0, credits_at=?, last_error=? WHERE id=1",
         (NOW(), "Prospeo has no credits left."))


def _paced(kind):
    """Prospeo's limits (Starter plan): enrich 5 a second, search 1 a second. We keep to one call per
    PROSPEO_SECONDS_BETWEEN_CALLS for each kind."""
    m = db.get_meta("prospeo_calls") or {}
    now = NOW()
    if now - (m.get(kind) or 0) < max(0.0, cfg.PROSPEO_SECONDS_BETWEEN_CALLS):
        return False
    m[kind] = now
    db.set_meta("prospeo_calls", m)
    return True


def _log(pull_id, c, result, cost, email, note):
    keys = db.person_keys(c.get("name"), c.get("company"), c.get("li_url"), c.get("row_email")) if c else []
    db.x("INSERT INTO prospeo_log(at,pull_id,contact_id,person_key,result,cost,email,note) VALUES(?,?,?,?,?,?,?,?)",
         (NOW(), pull_id, c["id"] if c else None, "\n".join(keys) or None, result, int(cost or 0), email,
          (note or "")[:300]))


def recently_asked(keys):
    """The last final answer about this person in the last 90 days (Prospeo doesn't charge again within 90 days,
    but asking again would still use a request; a found email is simply reused)."""
    since = NOW() - 90 * 86400
    for k in keys:
        r = db.q1("SELECT * FROM prospeo_log WHERE instr(char(10) || person_key || char(10), ?) > 0 AND at>=? AND "
                  "result IN ('found','none','mismatch') ORDER BY id DESC LIMIT 1", ("\n" + k + "\n", since))
        if r:
            return r
    return None


# ---------------------------------------------------------------- email lookups
def lookup_input(c):
    """What Prospeo needs to match one person, or None when there isn't enough."""
    item = {"identifier": str(c["id"])}
    if c.get("prospeo_pid"):
        item["person_id"] = c["prospeo_pid"]
        return item
    first, last = (c.get("first_name") or "").strip(), (c.get("last_name") or "").strip()
    if not (first and last):
        parts = (c.get("name") or "").split()
        if len(parts) >= 2:
            first, last = first or parts[0], last or parts[-1]
    dom = db.norm_domain(c.get("domain"))
    li = (c.get("li_url") or "").strip()
    if first and last and dom:
        item.update(first_name=first, last_name=last, company_website=dom)
        if db.norm_li(li):
            item["linkedin_url"] = li if li.lower().startswith("http") else "https://" + li.lstrip("/")
        return item
    if db.norm_li(li):
        item["linkedin_url"] = li if li.lower().startswith("http") else "https://" + li.lstrip("/")
        return item
    return None


def _email_of(entry):
    """(email, why_not) from one matched entry: only a revealed, VERIFIED, complete address."""
    person = entry.get("person") if isinstance(entry.get("person"), dict) else {}
    e = person.get("email") if isinstance(person.get("email"), dict) else {}
    status = str(e.get("status") or "").upper()
    addr = db.norm_email(e.get("email"))
    if status != "VERIFIED":
        return None, "Prospeo had no verified email for this person."
    if not e.get("revealed", True) or not addr or "*" in (e.get("email") or ""):
        return None, "Prospeo's email wasn't revealed (not used)."
    return addr, None


def enrich(people, pull_id):
    """Look these people up in one call (up to 50). Returns ({contact_id: (result, email, note)}, stop) where result is
    'found' | 'none' | 'mismatch' | 'error' and stop is None, 'later' or a reason."""
    rows = [(c, lookup_input(c)) for c in people]
    rows = [(c, it) for c, it in rows if it][:50]
    if not rows:
        return {}, "nothing to look up"
    ok, why = ready()
    if not ok:
        return {}, why
    if not _paced("enrich"):
        return {}, "later"
    body = {"only_verified_email": True, **NEVER_MOBILE, "data": [it for _, it in rows]}
    try:
        with _client() as cl:
            r = cl.post(_url("/bulk-enrich-person"), headers=_headers(), content=json.dumps(body))
    except httpx.HTTPError as e:
        _error(f"Prospeo didn't answer ({type(e).__name__})")
        return {c["id"]: ("error", None, "Prospeo didn't answer; asked again later.") for c, _ in rows}, "error"
    resp = _json(r)
    _sample("bulk-enrich-person", r.status_code, resp)
    if r.status_code == 429:
        _slow_down()
        return {}, "later"
    code = _code(resp)
    if r.status_code != 200 or not isinstance(resp, dict) or resp.get("error"):
        if "INSUFFICIENT_CREDITS" in code:
            _no_credits()
            return {}, "Prospeo has no credits left."
        if "INVALID_API_KEY" in code:
            _error("Prospeo didn't accept the API key (Accounts page).")
            return {}, "Prospeo didn't accept the API key."
        _error(f"Prospeo: {code or 'HTTP ' + str(r.status_code)}")
        return {c["id"]: ("error", None, f"Prospeo error ({code or r.status_code}); asked again later.")
                for c, _ in rows}, "error"
    _ok()
    by_id = {str(c["id"]): c for c, _ in rows}
    out = {}
    for entry in resp.get("matched") or []:
        if not isinstance(entry, dict):
            continue
        c = by_id.get(str(entry.get("identifier")))
        if not c or c["id"] in out:
            continue                                  # never matched by position: a wrong match = wrong email
        email, why_not = _email_of(entry)
        dom = db.norm_domain(c.get("domain"))
        if email and dom and not (email.endswith("@" + dom) or email.split("@")[1].endswith("." + dom)):
            if c.get("prospeo_pid"):
                comp = entry.get("company") if isinstance(entry.get("company"), dict) else {}
                cdom = db.norm_domain(comp.get("domain") or comp.get("website"))
                if cdom and (email.endswith("@" + cdom) or email.split("@")[1].endswith("." + cdom)):
                    out[c["id"]] = ("found", email, "Found by Prospeo (verified).")
                    continue
            out[c["id"]] = ("mismatch", None, f"Prospeo's email ({email.split('@')[-1]}) isn't at this person's "
                                              f"company (not used).")
        elif email:
            out[c["id"]] = ("found", email, "Found by Prospeo (verified).")
        else:
            out[c["id"]] = ("none", None, why_not)
    for ident in (resp.get("not_matched") or []):
        c = by_id.get(str(ident))
        if c and c["id"] not in out:
            out[c["id"]] = ("none", None, "Prospeo has no verified email for this person.")
    for ident in (resp.get("invalid_datapoints") or []):
        c = by_id.get(str(ident))
        if c and c["id"] not in out:
            out[c["id"]] = ("none", None, "Not enough details for Prospeo to match this person.")
    for c, _ in rows:
        if c["id"] not in out:
            out[c["id"]] = ("error", None, "Prospeo's answer didn't mention this person; asked again later.")
    # the books: what Prospeo says it charged for this call, on one row; each person's answer on its own row (cost 0)
    try:
        cost = int(float(resp.get("total_cost") or 0))
    except (TypeError, ValueError):
        cost = sum(1 for v in out.values() if v[0] in ("found", "mismatch"))
    db.x("INSERT INTO prospeo_log(at,pull_id,contact_id,person_key,result,cost,email,note) VALUES(?,?,?,?,?,?,?,?)",
         (NOW(), pull_id, None, None, "charge", cost, None, f"email lookups: {len(rows)} people, "
                                                             f"{sum(1 for v in out.values() if v[0] == 'found')} found"))
    for c, _ in rows:
        res, email, note = out[c["id"]]
        if res != "error":
            _log(pull_id, c, res, 0, email, note)
    note_spent_credits(cost)
    return out, None


def note_spent_credits(n):
    r = _row()
    if r and r["credits"] is not None and n:
        db.x("UPDATE prospeo SET credits=MAX(0, credits-?), credits_at=? WHERE id=1", (n, NOW()))


# ---------------------------------------------------------------- people search
def search_body(websites, titles, title_out, countries, page, with_location=True):
    f = {"company": {"websites": {"include": [db.norm_domain(w) for w in websites if db.norm_domain(w)][:500]}}}
    t_in = [t for t in (titles or []) if 2 <= len(t) <= 100][:100]
    if t_in:
        f["person_job_title"] = {"include": t_in, "match_mode": "CONTAINS"}
        t_out = [t for t in (title_out or []) if 2 <= len(t) <= 100][:100]
        if t_out:
            f["person_job_title"]["exclude"] = t_out
    if with_location and countries:
        f["person_location_search"] = {"include": [c for c in countries if c][:100]}
    return {"page": max(1, int(page or 1)), "filters": f}


def find_people(websites, titles, title_out, countries, page=1, pull_id=None):
    """One page (up to 25 people) of Prospeo's people search. 1 credit if it returns anyone (nothing for an empty
    page or the same page within 30 days). Returns (people, more, cost, stop); stop is None, 'later' or a reason."""
    ok, why = search_ready()
    if not ok:
        return [], False, 0, why
    if not _paced("search"):
        return [], True, 0, "later"
    loc = db.get_meta("prospeo_location_ok")
    for with_loc in ((True, False) if loc is not False else (False,)):
        body = search_body(websites, titles, title_out, countries, page, with_loc)
        try:
            with _client() as cl:
                r = cl.post(_url("/search-person"), headers=_headers(), content=json.dumps(body))
        except httpx.HTTPError as e:
            _error(f"Prospeo search didn't answer ({type(e).__name__})")
            return [], True, 0, "later"
        resp = _json(r)
        _sample("search-person", r.status_code, resp)
        if r.status_code == 429:
            _slow_down()
            return [], True, 0, "later"
        code = _code(resp)
        if r.status_code == 200 and isinstance(resp, dict) and not resp.get("error"):
            if with_loc and countries and loc is None:
                db.set_meta("prospeo_location_ok", True)
            break
        if "NO_RESULTS" in code:
            _ok()
            return [], False, 0, None
        if "INVALID_FILTERS" in code and with_loc and countries:
            db.set_meta("prospeo_location_ok", False)   # country names not taken: filter countries here instead
            continue
        if "INSUFFICIENT_CREDITS" in code:
            _no_credits()
            return [], False, 0, "Prospeo has no credits left."
        if "PLAN_REQUIRED" in code:
            return [], False, 0, "Prospeo's plan doesn't include people search (PLAN_REQUIRED)."
        _error(f"Prospeo search: {code or 'HTTP ' + str(r.status_code)}")
        return [], False, 0, f"Prospeo didn't accept the search ({code or r.status_code})."
    else:
        return [], False, 0, "Prospeo didn't accept the search."
    _ok()
    results = [x for x in (resp.get("results") or []) if isinstance(x, dict)]
    cost = 0 if resp.get("free") or not results else 1
    db.x("INSERT INTO prospeo_log(at,pull_id,contact_id,person_key,result,cost,email,note) VALUES(?,?,?,?,?,?,?,?)",
         (NOW(), pull_id, None, None, "search", cost, None,
          f"people search page {page}: {len(results)} people at {len(websites)} companies"
          + (" (free: same page within 30 days)" if resp.get("free") else "")))
    note_spent_credits(cost)
    pag = resp.get("pagination") if isinstance(resp.get("pagination"), dict) else {}
    try:
        more = int(pag.get("current_page") or page) < int(pag.get("total_page") or 0)
    except (TypeError, ValueError):
        more = False
    return results, more, cost, None


def _pick(d, *names):
    for n in names:
        v = d
        for p in n.split("."):
            v = v.get(p) if isinstance(v, dict) else None
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def read_result(res):
    """One person from a search page, in Lead Puller's terms. {} if unreadable."""
    person = res.get("person") if isinstance(res.get("person"), dict) else {}
    comp = res.get("company") if isinstance(res.get("company"), dict) else {}
    pid = _pick(person, "person_id", "id")
    first = _pick(person, "first_name", "firstName")
    last = _pick(person, "last_name", "lastName")
    full = _pick(person, "full_name", "fullName", "name") or f"{first} {last}".strip()
    if not (first and last) and len(full.split()) >= 2:
        first, last = first or full.split()[0], last or full.split()[-1]
    site = _pick(comp, "domain", "website") or _pick(person, "company_website", "company_domain")
    li = _pick(person, "linkedin_url", "linkedin")
    if li and "linkedin.com" not in li.lower():
        li = ""
    country = _pick(person, "location.country", "country", "location.country_code")
    if not (pid and first and last and site):
        return {}
    return {"prospeo_pid": pid, "first_name": first, "last_name": last, "name": f"{first} {last}",
            "title": _pick(person, "current_job_title", "job_title", "title", "headline"),
            "domain": db.norm_domain(site), "company": _pick(comp, "name"), "li_url": li, "country": country}
