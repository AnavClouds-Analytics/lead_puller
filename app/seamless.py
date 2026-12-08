"""Seamless.AI v1 API client: per-endpoint rate limiting, 429 back-off, the live balance from every answer,
and never an automatic resend of a call that may already have been charged."""
import collections
import math
import threading
import time

import httpx

from . import db
from .config import cfg

TRANSPORT = None          # tests swap in an httpx.MockTransport
NOW = time.time           # tests swap in a fake clock
SLEEP = time.sleep

TERMINAL = {"done", "error", "missing", "duplicate", "not found", "contact-already-researched",
            "no license or credits available"}
NOT_CHARGED = {"duplicate", "contact-already-researched", "error"}

# 2.8.3: Seamless's own codes when it won't do an email-only lookup (account locked to Full Contact, email turned off
# for the organization, or an old plan without per-component pricing). Nothing is charged when it refuses.
REFUSED_EMAIL_ONLY = ("fullcontactrequired", "component-disabled-for-org", "variable-credits-disabled")
_RESEARCH_LOCK = threading.Lock()      # one research request at a time, so each one's price can be read on its own


class SeamlessError(Exception):
    def __init__(self, message, code=None, status=None):
        super().__init__(message)
        self.code = code
        self.status = status


class _Limiter:
    def __init__(self):
        self.calls = collections.defaultdict(collections.deque)
        self.blocked_until = collections.defaultdict(float)
        self.lock = threading.Lock()

    def wait(self, endpoint):
        while True:
            with self.lock:
                now = NOW()
                dq = self.calls[endpoint]
                while dq and now - dq[0] > 60:
                    dq.popleft()
                wait_for = max(0.0, self.blocked_until[endpoint] - now)
                if not wait_for and len(dq) >= cfg.RATE_LIMIT_PER_MIN:
                    wait_for = 60 - (now - dq[0]) + 0.05
                if not wait_for:
                    dq.append(now)
                    return
            SLEEP(min(wait_for, 5))

    def block(self, endpoint, until):
        with self.lock:
            self.blocked_until[endpoint] = max(self.blocked_until[endpoint], until)


limiter = _Limiter()


def clean_key(raw):
    """A pasted key often carries extras: spaces, line breaks, invisible characters, quotes or a 'Token' prefix."""
    k = "".join(ch for ch in (raw or "") if ch.isprintable() and not ch.isspace())
    k = k.strip("'\"`")
    for prefix in ("Token:", "Token", "Bearer"):
        if k.lower().startswith(prefix.lower()) and len(k) > len(prefix) + 8:
            k = k[len(prefix):].lstrip(":")
    return k


def _says(resp):
    try:
        body = resp.json()
    except Exception:
        return (resp.text or "").strip()[:160]
    if isinstance(body, dict):
        for k in ("message", "msg", "error", "detail", "code"):
            if isinstance(body.get(k), str) and body[k].strip():
                return body[k].strip()[:160]
    return ""


def _json(resp):
    try:
        return resp.json() or {}
    except Exception:
        return {}


def balance_of(resp):
    v = resp.headers.get("X-PublicAPI-Credits")
    try:
        return int(float(v)) if v is not None else None
    except ValueError:
        return None


def _record_balance(resp, account):
    bal = balance_of(resp)
    if bal is not None and account and account.get("id"):
        db.x("UPDATE accounts SET balance=?, balance_at=?, last_error=NULL WHERE id=?", (bal, time.time(), account["id"]))
        account["balance"] = bal
    return bal


def _email_only_refused(resp, account):
    """2.8.3: Seamless refused to look people up for their email only. Never a reason to pay for Full Contact
    instead: the pull pauses with Seamless's own words."""
    body = _json(resp)
    said = _says(resp)
    text = " ".join(str(v) for v in ([body.get("code"), body.get("error"), said] if isinstance(body, dict) else [said])
                    if v).lower()
    hit = next((c for c in REFUSED_EMAIL_ONLY if c in text), None)
    if not hit and not (resp.status_code == 400 and "researchtype" in text):
        return None
    who = account.get("name") or "this account"
    why = {"fullcontactrequired": f"{who} is locked to Full Contact (6 credits a person)",
           "component-disabled-for-org": f"email lookups are switched off for {who}'s Seamless organization",
           "variable-credits-disabled": f"{who}'s Seamless plan doesn't have per-item pricing, so every lookup costs "
                                        f"Full Contact (6 credits a person)"}.get(hit, f"Seamless won't do email-only "
                                                                                       f"lookups for {who}")
    return SeamlessError(f"Seamless refused an email-only lookup: {why}" + (f" (Seamless said: “{said}”)" if said else "")
                         + ". Nothing was charged. In Seamless, set Settings → Company Settings → Contact Management → "
                           "Contact Data to Emails only for this user (and unlock it), or ask Seamless support to enable "
                           "email-only API lookups, then press Resume.", code="emailOnlyRefused", status=resp.status_code)


def _request(method, path, endpoint, *, account, json=None, params=None, retries=6, safe_to_retry=True):
    """safe_to_retry=False for research: if Seamless errors or times out after receiving the request we can't
    know whether it charged, so the call is never resent automatically (code 'unconfirmed')."""
    key = (account or {}).get("api_key")
    if not key:
        raise SeamlessError("No Seamless API key. Add one on the Accounts page.", code="noKey")
    headers = {"Token": key, "Content-Type": "application/json", "Accept": "application/json"}
    for attempt in range(retries):
        limiter.wait(endpoint)
        try:
            with httpx.Client(timeout=60, transport=TRANSPORT) as c:
                resp = c.request(method, cfg.SEAMLESS_BASE_URL + path, json=json, params=params, headers=headers)
        except httpx.HTTPError as e:
            if not safe_to_retry and not isinstance(e, httpx.ConnectError):
                raise SeamlessError(f"Seamless did not answer ({type(e).__name__}).", code="unconfirmed")
            if attempt == retries - 1:
                raise SeamlessError(f"Could not reach Seamless: {e}", code="network")
            SLEEP(min(2 ** attempt, 30))
            continue
        _record_balance(resp, account)
        st = resp.status_code
        if st == 429:
            try:
                until = float(resp.headers.get("X-RateLimit-Reset"))
            except (TypeError, ValueError):
                until = NOW() + 20
            limiter.block(endpoint, max(until, NOW() + 1))
            continue
        if st >= 500:
            if not safe_to_retry:
                raise SeamlessError(f"Seamless returned a server error ({st}).", code="unconfirmed", status=st)
            if attempt == retries - 1:
                raise SeamlessError(f"Seamless server error ({st}).", code="server", status=st)
            SLEEP(min(2 ** attempt, 30))
            continue
        if st in (400, 403) and endpoint == "research_contacts":
            refused = _email_only_refused(resp, account)
            if refused:
                raise refused
        if st in (401, 403):
            said = _says(resp)
            why = ("the key is wrong, incomplete or was replaced in Seamless" if st == 401 else
                   "the key is valid but this Seamless user isn't allowed to use the Public API")
            msg = (f"Seamless did not accept the API key of {account.get('name') or 'this account'} (error {st}: {why}"
                   + (f"; Seamless said: “{said}”" if said else "") + "). Copy the key again from that user's "
                   "Seamless → Settings → Public API, or ask Seamless to switch the Public API on for that user.")
            if account.get("id"):
                db.x("UPDATE accounts SET last_error=? WHERE id=?", (msg, account["id"]))
            raise SeamlessError(msg, code="badKey", status=st)
        if st == 422:
            body = _json(resp)
            code = body.get("code") or "422"
            if code == "insufficientCredits":
                msg = f"Not enough Seamless credits on {account.get('name') or 'this account'}."
            elif code == "missingLicense":
                msg = f"{account.get('name') or 'This account'} has no active Seamless Public API license."
            else:
                msg = _says(resp) or "Seamless rejected the request (422)."
            raise SeamlessError(msg, code=code, status=422)
        if st >= 400:
            raise SeamlessError(_says(resp) or f"Seamless error {st}", code="bad_request", status=st)
        return resp
    raise SeamlessError("Seamless kept rate-limiting the request; trying again shortly.", code="rateLimited")


# ---------------------------------------------------------------- endpoints
def test_connection(account):
    """Free: a place lookup costs nothing and its answer carries the live credit balance."""
    resp = _request("GET", "/search/locations", "locations", params={"q": "new york", "limit": 1}, account=account)
    return balance_of(resp)


def lookup_location(text, types, account, limit=10):
    params = {"q": text, "limit": limit}
    if types:
        params["types"] = types
    resp = _request("GET", "/search/locations", "locations", params=params, account=account)
    return _json(resp).get("data") or []


def search_credits(rows):
    """What a search page costs: Seamless charges 1 credit per 50 results returned (2.8.3: was counted as 1 per 10,
    5 times too high); empty pages are free."""
    return math.ceil(rows / max(1, cfg.SEAMLESS_SEARCH_ROWS_PER_CREDIT)) if rows else 0


def search_contacts(body, limit, next_token, account, pull_id=None, note="search page"):
    """One page of contact search. Seamless charges 1 credit per 50 rows returned (rounded up)."""
    payload = dict(body)
    payload["limit"] = int(limit)
    if next_token:
        payload["nextToken"] = next_token
    resp = _request("POST", "/search/contacts", "search_contacts", json=payload, account=account)
    data = _json(resp)
    rows = data.get("data") or []
    sup = data.get("supplementalData") or {}
    credits = search_credits(len(rows))
    if credits:
        db.log_credits(pull_id, account.get("id"), "search", credits, balance_of(resp), f"{note}, {len(rows)} rows")
    return rows, sup, credits


def _research(body, account, pull_id, note, price):
    """2.8.3: one research request, asking Seamless for the email only (1 credit a person, never the phone), with
    Seamless's real balance read just before and right after, so the real price of every person is known.

    The ledger gets what was asked for (1 a person); if Seamless took more, the extra is logged too, as
    'extra', so every total (credits used, cost per email, the pull's max, the monthly budget) shows what Seamless
    really took, and price['too_much'] tells the pull to pause."""
    if cfg.SEAMLESS_EMAIL_ONLY:
        body = dict(body, researchTypes=["email"])
    price = price if price is not None else {}
    with _RESEARCH_LOCK:
        before = None
        if cfg.SEAMLESS_PRICE_CHECK:
            try:
                before = test_connection(account)          # free: the live balance right before
            except SeamlessError:
                before = None
        price["before"] = before if before is not None else account.get("balance")
        resp = _request("POST", "/contacts/research", "research_contacts", json=body, safe_to_retry=False,
                        account=account)
    ids = _json(resp).get("requestIds") or []
    after = balance_of(resp)
    n = len(ids)
    charged = before - after if (before is not None and after is not None) else None
    price.update(n=n, after=after, charged=charged, too_much=False,
                 per_person=round(charged / n, 2) if (charged is not None and n) else None)
    if n:
        db.log_credits(pull_id, account.get("id"), "research", n, after, note.format(n=n))
        limit = n * max(1.0, cfg.SEAMLESS_MAX_PER_PERSON) + PRICE_SLACK
        if charged is not None and charged > limit:
            extra = charged - n
            db.log_credits(pull_id, account.get("id"), "extra", extra, after,
                           f"Seamless took {charged:,} credits for {n} people ({charged / n:.1f} a person), "
                           f"{extra:,} more than asked")
            price["too_much"] = True
    return ids


PRICE_SLACK = 3     # a few credits of leeway (another tool or a person using the same Seamless user at that moment)


def research_contacts(search_result_ids, account, pull_id=None, price=None):
    """Submit searchResultIds for research (1 credit each, email only). Returns requestIds (same order as sent)."""
    return _research({"searchResultIds": list(search_result_ids)}, account, pull_id, "research {n} people", price)


def poll_research(request_ids, account):
    """Free. Must use the account that sent the research request."""
    resp = _request("GET", "/contacts/research/poll", "poll", params={"requestIds": ",".join(request_ids)},
                    account=account)
    return _json(resp).get("data") or []


def saved_contacts(start_iso, end_iso, page, account, limit=500):
    """Free: contacts already researched in this Seamless account."""
    resp = _request("GET", "/contacts", "org_contacts",
                    params={"startDate": start_iso, "endDate": end_iso, "page": page, "limit": limit}, account=account)
    return _json(resp).get("data") or []


# ---------------------------------------------------------------- 2.3: look up people from your own file
def clue_for(c):
    """What Seamless needs to find one person without a search: LinkedIn, else full name + company (+ job title)."""
    li = (c.get("li_url") or "").strip()
    if db.norm_li(li):
        return {"liProfileUrl": li if li.lower().startswith("http") else "https://" + li.lstrip("/")}
    company = (c.get("company") or "").strip()
    if not company and c.get("domain"):
        label = db.norm_domain(c["domain"]).split(".")[0]
        company = " ".join(w.capitalize() for w in label.replace("_", "-").split("-") if w)
    out = {"contactName": (c.get("name") or "").strip(), "companyName": company}
    if c.get("title"):
        out["title"] = c["title"]
    return out


def research_clues(clues, account, pull_id=None, price=None):
    """Research people by LinkedIn / name + company (1 credit each, email only). Returns requestIds (same order)."""
    return _research({"contacts": list(clues), "isJobChange": False}, account, pull_id,
                     "look up {n} people from your file", price)
