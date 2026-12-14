"""The pull engine. One pull runs at a time (others wait in line), in small steps that are saved as they go,
so a restart continues exactly where it was.

Where credits go, and how each is saved:
  search    1 credit per 50 people Seamless shows (including people the tool then skips).
            - pages are sized to what's still needed, never bigger;
            - each search is split by company size, and every slice remembers where it stopped, per account,
              so a re-run never pays to see the same pages again;
            - a fully scanned slice is later asked only for people updated since then (FRESH_RESCAN);
            - a slice where new people have become expensive is left for later (MOVE_ON_*);
            - people found but not needed are kept ("banked") and used first next time, without searching.
  research  1 credit per person sent (2.8.3: the email only, never the phone; the real price is read from
            Seamless's balance on every lookup, the first lookup on each account is a small test, and the pull
            pauses if a person costs more than SEAMLESS_MAX_PER_PERSON).
            - email guessing first: where a company's email format is known from a real email, the address is
              built and checked with MillionVerifier; only a "valid" answer is used (no Seamless credit), anything
              else is paid for in Seamless as usual. At a new company one person is paid for first to learn the
              format, the others wait for that answer;
            - nobody already pulled (any account, by email, LinkedIn or name + company), nobody already
              researched in your Seamless accounts, nobody on do-not-pull, no company without a website or
              without an email server, no more than N per company;
            - only as many as are needed to reach the target (at the email rate seen so far);
            - checked again right before paying; never resent automatically after an error;
            - max credits per pull and the monthly budgets are never exceeded.
"""
import collections
import hashlib
import json
import math
import re
import threading
import time

from . import accounts, companies as CO, db, dnscheck, filters as F, guess, icypeas, memory, prospeo, seamless, verifier
from .config import cfg

NOW = time.time            # tests swap in a fake clock


class PullError(Exception):
    pass


DELIVERABLE = "state='done' AND email IS NOT NULL AND email!='' AND LOWER(COALESCE(email_status,''))!='invalid' AND dup_email=0"
# People actually researched in Seamless (guesses, Icypeas finds and enrichment rows filled from what you
# already had are never counted in Seamless's email rate). 2.3: "submitted_at IS NOT NULL" added.
NOT_GUESSED = "COALESCE(email_source,'')!='guessed' AND submitted_at IS NOT NULL"
C_DELIVERABLE = ("c.state='done' AND c.email IS NOT NULL AND c.email!='' AND LOWER(COALESCE(c.email_status,''))!='invalid' "
                 "AND c.dup_email=0")                       # DELIVERABLE for "contacts c" joined to another table
OPEN_STATES = ("kept", "queued", "done", "unconfirmed", "timed_out", "no_email", "failed")


# ================================================================ creating and controlling pulls
def create_pull(name, prompt, filters, target, max_credits=None, account_choice="auto", max_per_company=None,
                rerun_of=None, company_list=None, include_recent=False, split_sizes="", split_countries=""):
    f = F.clean(filters)
    split_sizes = "even" if str(split_sizes or "").lower() == "even" else ""
    split_countries = "even" if str(split_countries or "").lower() == "even" else ""
    items = None
    if company_list is not None:
        items = CO.check(company_list, skip_recent=rerun_of is None and not include_recent)
        if not any(i["status"] == "ready" for i in items):
            if any(i["status"] == "done_before" for i in items):
                raise PullError(f"All of these companies were already in a pull in the last {cfg.COMPANY_SKIP_DAYS} days, "
                                f"so their people are already pulled. Tick \"Include them anyway\" to search them again (only new people "
                                f"are pulled; nobody is paid for twice).")
            raise PullError("None of those companies has a website Lead Puller can search. Add websites (e.g. acme.com).")
        f = CO.people_filters(f)
        if max_per_company in (None, "", 0, "0"):
            max_per_company = cfg.DEFAULT_PER_COMPANY
    elif not F.meaningful(f):
        raise PullError("Pick at least one search filter (for example a job title, country or industry).")
    target = int(target or 0)
    if target < 1:
        raise PullError("Enter how many contacts with email you want.")
    if items is not None:
        target = min(target, sum(1 for i in items if i["status"] == "ready") * max(1, int(max_per_company)))
    if max_credits in (None, "", 0):
        max_credits = math.ceil(target * cfg.DEFAULT_MAX_CREDITS_PER_EMAIL)
    max_credits = int(max_credits)
    if max_credits < 1:
        raise PullError("Max credits must be at least 1.")
    if account_choice not in (None, "", "auto") and not accounts.get(int(account_choice)):
        raise PullError("That Seamless account doesn't exist.")
    if not accounts.ordered_for(account_choice or "auto"):
        raise PullError("No Seamless account is switched on. Add your API key on the Accounts page.")
    cap = cfg.MAX_PER_COMPANY if max_per_company in (None, "") else max(0, int(max_per_company))
    now = NOW()
    default_name = F.summary(f) if items is None else f"{sum(1 for i in items if i['status'] == 'ready')} companies" + (
        f" · {F.summary(f)}" if F.summary(f) != "No filters" else "")
    if items is not None:
        split_sizes = split_countries = ""                 # 2.7: company lists are searched by company, not split
    pid = db.x("""INSERT INTO pulls(name,prompt,filters_json,target,max_credits,max_per_company,account_choice,status,
                  created_at,updated_at,rerun_of,mode,split_sizes,split_countries) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
               ((name or default_name)[:90], prompt or "", json.dumps(f), target, max_credits, cap,
                str(account_choice or "auto"), "queued", now, now, rerun_of, "companies" if items is not None else "filters",
                split_sizes, split_countries))
    if items is not None:
        CO.save_for_pull(pid, items)
    return pid


def pause(pid):
    p = db.get_pull(pid)
    if p and p["status"] in ("running", "queued"):
        db.update_pull(pid, status="paused", pause_kind="you", error="Paused by you.")


def resume(pid):
    p = db.get_pull(pid)
    if not p or p["status"] != "paused":
        return
    if not cfg.SPENDING_ENABLED:
        raise PullError("Spending is switched off (SPENDING_ENABLED=0 in .env).")
    slots = max(1, cfg.MAX_PULLS_AT_ONCE)
    busy = db.q1("SELECT COUNT(*) n FROM pulls WHERE status='running' AND id!=?", (pid,))["n"]
    if p["pause_kind"] == "price":
        _price_reset(pid)                          # 2.8.3: after a price pause, start again with a small test lookup
    db.update_pull(pid, status="running" if p["started_at"] and busy < slots else "queued", pause_kind=None, error=None,
                   errors_in_row=0,
                   rate_ack=1 if p["pause_kind"] == "low_rate" else p["rate_ack"])


def stop(pid):
    """Spend nothing more. People already sent for research (already paid for) still come back."""
    p = db.get_pull(pid)
    if not p or p["status"] in ("done", "failed"):
        return
    if p["status"] == "queued" or not p["started_at"]:
        return _finish(p, "Stopped by you before it started.")
    db.update_pull(pid, stopping=1, status="running" if p["status"] == "paused" else p["status"],
                   pause_kind=None, error=None)


def finish_now(pid):
    """Don't wait for slow answers: stop, and finish with what has come back (late answers still fill in free)."""
    stop(pid)
    p = db.get_pull(pid)
    if p["status"] == "done":
        return
    _give_up(pid, "Finished without waiting for Seamless (you pressed Finish now).")
    _finish(db.get_pull(pid), "Stopped by you. Answers still on their way are filled in free if they arrive.")


def stop_all():
    n = 0
    for r in db.q("SELECT id FROM pulls WHERE status IN ('running','queued','paused')"):
        stop(r["id"])
        n += 1
    return n


# ================================================================ helpers
def _hash(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:20]


def _ceil10(n):
    return int(math.ceil(max(1, n) / 10.0) * 10)


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def counts(pid):
    one = lambda sql, a=(): db.q1(sql, (pid, *a))["n"]
    return {
        "emails": one(f"SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND {DELIVERABLE}"),
        "pending": one("SELECT COUNT(*) n FROM research_requests WHERE pull_id=? AND resolved_at IS NULL"),
        "kept": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state='kept'"),
        "researched": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND submitted_at IS NOT NULL"),
        "seen": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state!='banked_in' AND COALESCE(icy_search,0)=0 "
                    "AND prospeo_pid IS NULL"),
        "icy_seen": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND COALESCE(icy_search,0)=1"),
        "pro_seen": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL"),
        "skipped": one("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state='skipped'"),
    }


def hit_rate(pid):
    """Share of people researched who come back with a usable email: this pull, else your history, else .env."""
    r = db.q1(f"""SELECT COUNT(*) n, SUM(CASE WHEN {DELIVERABLE} THEN 1 ELSE 0 END) e FROM contacts
                  WHERE pull_id=? AND state IN ('done','no_email','failed') AND filled_free=0 AND {NOT_GUESSED}""", (pid,))
    if r["n"] >= 20:
        return min(1.0, max(0.05, (r["e"] or 0) / r["n"]))
    r = db.q1(f"""SELECT COUNT(*) n, SUM(CASE WHEN {DELIVERABLE} THEN 1 ELSE 0 END) e FROM
                  (SELECT * FROM contacts WHERE state IN ('done','no_email','failed') AND filled_free=0 AND {NOT_GUESSED}
                   ORDER BY id DESC LIMIT 2000)""")
    if r["n"] >= 50:
        return min(1.0, max(0.05, (r["e"] or 0) / r["n"]))
    return min(1.0, max(0.05, cfg.EXPECTED_EMAIL_RATE / 100.0))


def credits_left(p):
    return p["max_credits"] - db.pull_spend(p["id"])


def _room(p, acct):
    u = accounts.usable(acct)
    left = credits_left(p)
    return left if u is None else min(u, left)


def _pick_account(p, need):
    """The pull's current account if it can still spend `need`, else the next one in your order that can."""
    order = accounts.ordered_for(p["account_choice"])
    cur = next((a for a in order if a["id"] == p["current_account_id"]), None)
    if cur:
        order = [cur] + [a for a in order if a["id"] != cur["id"]]
    for a in order:
        u = accounts.usable(a)
        if u is None or u >= need:
            return a
    return None


# ================================================================ slices
def _plan_companies(p):
    """Company lists: one search per batch of up to COMPANY_BATCH websites (Seamless allows 100)."""
    doms = CO.ready_domains(p["id"])
    n = max(1, min(100, cfg.COMPANY_BATCH))
    base = F.search_body(p["filters"])
    with db.tx() as c:
        for i in range(0, len(doms), n):
            chunk = doms[i:i + n]
            body = dict(base, companyDomain=chunk)
            c.execute("INSERT INTO pull_slices(pull_id,idx,label,size_value,skey) VALUES(?,?,?,?,?)",
                      (p["id"], i // n * 10, f"Companies {i + 1}–{i + len(chunk)}", json.dumps({"domains": chunk}),
                       _hash(body)))


def _slice_domains(sl):
    try:
        v = json.loads(sl["size_value"] or "null")
    except ValueError:
        return None
    return v.get("domains") if isinstance(v, dict) else None


def _plan(p):
    """Split the search into company-size slices (each remembered separately, per account)."""
    if p.get("mode") == "enrich":
        return                                         # 2.3: the people come from your file, nothing is searched
    if p.get("mode") == "companies":
        return _plan_companies(p)
    f = p["filters"]
    base = F.search_body(f)
    base.pop("companySize", None)
    if _split_axes(p) != ([None], [None]):
        return _plan_groups(p, base)
    plan = []
    if cfg.SLICE_BY_COMPANY_SIZE:
        sizes, chosen = F.size_slices(f)
        plan = [(s, s) for s in sizes]
        if not chosen:
            plan.append(("Company size not on record", None))
    else:
        inc = F.search_body(f).get("companySize")
        plan = [("Whole search", json.dumps(inc) if inc else None)]
    rows = []
    for label, size in plan:
        body = dict(base)
        if size is not None:
            body["companySize"] = json.loads(size) if size.startswith("[") else [size]
        elif cfg.SLICE_BY_COMPANY_SIZE:
            body["_slice"] = "rest"
        skey = _hash(body)
        hist = db.q("SELECT * FROM scan_state WHERE skey=?", (skey,))
        live = any(h["next_token"] for h in hist)
        done = any(h["exhausted_at"] for h in hist)
        rows_seen = sum(h["rows"] for h in hist)
        kept = sum(h["kept"] for h in hist)
        rate = kept / rows_seen if rows_seen else 1.0
        group = 0 if live else (1 if not done else 2)
        if size is None and cfg.SLICE_BY_COMPANY_SIZE:
            group = 9                                  # the catch-all goes last
        rows.append((group, -rate, label, size, skey))
    rows.sort(key=lambda r: (r[0], r[1]))
    with db.tx() as c:
        for i, (_, _, label, size, skey) in enumerate(rows):
            c.execute("INSERT INTO pull_slices(pull_id,idx,label,size_value,skey) VALUES(?,?,?,?,?)",
                      (p["id"], i, label, size, skey))


# ---------------------------------------------------------------- 2.7: even split across sizes / countries
MIN_PER_GROUP = 10        # 2.7: an even split needs at least this many emails per size / country


def _split_axes(p):
    """The groups a pull is split into: (sizes, countries). [None] on an axis = not split that way."""
    if p.get("mode") not in (None, "", "filters"):
        return [None], [None]
    f = p["filters"]
    sizes, countries = [None], [None]
    if p.get("split_sizes") == "even":
        chosen = F.size_slices(f)
        if chosen[1] and len(chosen[0]) >= 2:
            sizes = list(chosen[0])
    if p.get("split_countries") == "even":
        cs = [c for c in F._ins(f, "contactCountry") if c and not str(c).startswith("-")]
        if len(cs) >= 2:
            countries = cs
    # Each group's first search page costs at least 1 credit, so a group must be worth at least MIN_PER_GROUP emails:
    # too many groups for the target -> split one way only, else not at all (in order)
    fits = lambda s_, c_: (p.get("target") or 0) >= MIN_PER_GROUP * len(s_) * len(c_)
    for s_, c_ in ((sizes, countries), (sizes, [None]), ([None], countries)):
        if fits(s_, c_):
            return s_, c_
    return [None], [None]


def _country_body(body, country):
    if country is None:
        return body
    keep = [v for v in (body.get("contactCountry") or []) if str(v).startswith("-")]
    return dict(body, contactCountry=[country] + keep)


def _group_label(size, country):
    return " · ".join(x for x in (size, country) if x)


def _plan_groups(p, base):
    """One group per size and/or country you picked; each group is scanned through its own slices (a group with no
    fixed size is split by size exactly like a normal pull, cheapest first)."""
    sizes, countries = _split_axes(p)
    rows, idx = [], 0
    for size in sizes:
        for country in countries:
            gbase = _country_body(base, country)
            if size is not None:
                plan = [(size, size)]
            elif cfg.SLICE_BY_COMPANY_SIZE:
                ss, chosen = F.size_slices(p["filters"])
                plan = [(s_, s_) for s_ in ss] + ([] if chosen else [("Company size not on record", None)])
            else:
                inc = F.search_body(p["filters"]).get("companySize")
                plan = [("Whole search", json.dumps(inc) if inc else None)]
            grp = _group_label(size, country)
            part = []
            for label, sz in plan:
                body = dict(gbase)
                if sz is not None:
                    body["companySize"] = json.loads(sz) if sz.startswith("[") else [sz]
                elif cfg.SLICE_BY_COMPANY_SIZE:
                    body["_slice"] = "rest"
                skey = _hash(body)
                hist = db.q("SELECT * FROM scan_state WHERE skey=?", (skey,))
                live = any(h["next_token"] for h in hist)
                done = any(h["exhausted_at"] for h in hist)
                seen = sum(h["rows"] for h in hist)
                rate = sum(h["kept"] for h in hist) / seen if seen else 1.0
                order = 0 if live else (1 if not done else 2)
                if sz is None and cfg.SLICE_BY_COMPANY_SIZE:
                    order = 9
                lab = label if size is None and country is None else (
                    grp if size is not None else f"{country} · {label}")
                part.append((order, -rate, lab, sz, skey, grp, country))
            part.sort(key=lambda r: (r[0], r[1]))
            rows += part
    with db.tx() as c:
        for i, (_, _, label, sz, skey, grp, country) in enumerate(rows):
            c.execute("INSERT INTO pull_slices(pull_id,idx,label,size_value,skey,grp,country_value) VALUES(?,?,?,?,?,?,?)",
                      (p["id"], i, label, sz, skey, grp, country))


def group_stats(p, hit=None):
    """2.7: per group: emails so far, people on their way, its share of the target and whether it can still search.
    A group that has run out of people (or got too expensive) keeps what it has; its unused share goes to the others."""
    pid = p["id"]
    groups = [r["grp"] for r in db.q("SELECT grp FROM pull_slices WHERE pull_id=? AND grp IS NOT NULL "
                                       "GROUP BY grp ORDER BY MIN(idx)", (pid,))]
    if not groups:
        return []
    hit = hit_rate(pid) if hit is None else hit
    rows = {r["grp"]: r for r in db.q(f"""SELECT s.grp, SUM(CASE WHEN {C_DELIVERABLE} THEN 1 ELSE 0 END) emails,
              SUM(CASE WHEN c.state='kept' THEN 1 ELSE 0 END) kept,
              SUM(CASE WHEN c.state IN ('queued','unconfirmed','timed_out') THEN 1 ELSE 0 END) waiting
              FROM contacts c JOIN pull_slices s ON s.id=c.slice_id WHERE c.pull_id=? AND s.grp IS NOT NULL
              GROUP BY s.grp""", (pid,))}
    open_ = {r["grp"] for r in db.q("SELECT DISTINCT grp FROM pull_slices WHERE pull_id=? AND grp IS NOT NULL "
                                     "AND state IN ('todo','scanning')", (pid,))}
    ended = {r["grp"] for r in db.q("SELECT DISTINCT grp FROM pull_slices WHERE pull_id=? AND grp IS NOT NULL "
                                     "AND state='left'", (pid,))}            # the pull finished before it ran out
    out = []
    for g in groups:
        r = rows.get(g) or {}
        e, k, w = int(r.get("emails") or 0), int(r.get("kept") or 0), int(r.get("waiting") or 0)
        out.append({"group": g, "emails": e, "kept": k, "waiting": w, "expected": e + (k + w) * hit, "open": g in open_,
                    "state": "open" if g in open_ else ("ended" if g in ended else "ran_out")})
    target = p["target"]
    closed = sum(x["expected"] for x in out if not x["open"])
    n_open = sum(1 for x in out if x["open"])
    even = target / len(out)
    share = max(0.0, target - closed) / n_open if n_open else 0.0
    for x in out:
        x["share"] = share if x["open"] else x["expected"]
        x["planned"] = round(even)
    return out


def _pick_slice(p, hit):
    """2.7: with an even split, search the group that is furthest behind its share; else the first slice as before.
    Returns (slice, most people to collect for it, hold). hold=True: every group has enough found or on its way, so
    nothing more is searched for now. The limit is None when the pull isn't split."""
    pid = p["id"]
    gs = group_stats(p, hit)
    if not gs:
        return _current_slice(pid), None, False
    cands = [g for g in gs if g["open"]]
    if not cands:
        return None, None, False
    short = [g for g in cands if g["expected"] < g["share"] - 1e-9]
    if not short:
        return None, None, True
    pick = min(short, key=lambda g: (g["expected"] / g["share"] if g["share"] else 1e9, g["expected"]))
    sl = db.q1("SELECT * FROM pull_slices WHERE pull_id=? AND grp=? AND state IN ('todo','scanning') ORDER BY idx LIMIT 1",
               (pid, pick["group"]))
    return sl, max(1, math.ceil((pick["share"] - pick["expected"]) / hit)), False


def _research_allowance(p, hit):
    """2.7: how many kept people an even split may pay for now, per group: only as many as its share still needs
    (a group that has run out may use everyone it found). None = the pull isn't split."""
    gs = group_stats(p, hit)
    if not gs:
        return None
    caps = {}
    for g in gs:
        need = g["share"] - (g["emails"] + g["waiting"] * hit)
        if need <= 1e-9 or not g["kept"]:
            continue
        cap = max(1, math.ceil(need / hit - 1e-9))
        if need <= 10:
            cap = min(cap, math.ceil(need) + 1)     # the last few: a small batch, so one group can't overshoot its share
        caps[g["group"]] = min(cap, g["kept"])
    return caps


def _slice_body(p, sl):
    body = F.search_body(p["filters"])
    doms = _slice_domains(sl)
    if doms is not None:
        body["companyDomain"] = doms
        return body
    body.pop("companySize", None)
    if sl.get("country_value"):
        body = _country_body(body, sl["country_value"])          # 2.7: one country of an even split
    if sl["size_value"] is not None:
        sv = sl["size_value"]
        body["companySize"] = json.loads(sv) if sv.startswith("[") else [sv]
    elif cfg.SLICE_BY_COMPANY_SIZE:
        # The catch-all: no size filter at all (people with no size on record). Sizes already covered by the
        # other slices show up again here, are skipped (already pulled) and cost 0.02 each to see, so this
        # slice only runs last and is watched by the same move-on rule.
        pass
    return body


def _current_slice(pid):
    return db.q1("SELECT * FROM pull_slices WHERE pull_id=? AND state IN ('todo','scanning') ORDER BY idx LIMIT 1",
                 (pid,))


# ================================================================ the step
_errors = {}


def tick():
    """One small step: poll answers for every pull that has some (free), then advance the one running pull."""
    for r in db.q("SELECT DISTINCT pull_id FROM research_requests WHERE resolved_at IS NULL"):
        p = db.get_pull(r["pull_id"])
        if p and p["status"] in ("running", "paused"):
            try:
                _poll(p)
            except seamless.SeamlessError:
                pass
    poll_late()
    try:
        icypeas_late()
    except Exception:                                    # never let a late Icypeas lookup stop the pulls
        pass
    try:
        prospeo_late()
    except Exception:                                    # never let a late Prospeo lookup stop the pulls
        pass
    try:
        verifier.maybe_refresh()          # 2.8.4: free; keeps MillionVerifier's real balance on screen (every few min)
    except Exception:                                    # noqa: BLE001 - never let a balance check stop the pulls
        pass
    # 2.8: up to MAX_PULLS_AT_ONCE pulls run side by side (same Seamless account); they take turns, a step each
    slots = max(1, cfg.MAX_PULLS_AT_ONCE)
    ids = [r["id"] for r in db.q("SELECT id FROM pulls WHERE status='running' ORDER BY id")]
    while len(ids) < slots:
        nxt = db.q1("SELECT id FROM pulls WHERE status='queued' ORDER BY id LIMIT 1")
        if not nxt:
            break
        db.update_pull(nxt["id"], status="running")
        ids.append(nxt["id"])
    if not ids:
        return False
    _RUNNING[0] = len(ids[:slots])
    for pid in ids[:slots]:
        p = db.get_pull(pid)
        if p and p["status"] == "running":
            _timed_step(p)
    return True


# ---------------------------------------------------------------- 2.8: where the time went
_TIMES = {}                     # pull id -> {"last": end of its last step, "phase": what it was doing, "acc": {...}}
_RUNNING = [1]                  # how many pulls took a turn in the last round
PHASES = {"search": "Searching Seamless", "guess": "Checking guesses (MillionVerifier)",
          "pay": "Sending people to Seamless", "wait": "Waiting for Seamless's answers",
          "icypeas": "Icypeas (second source)", "prospeo": "Prospeo (second source)",
          "turns": "Taking turns with your other pulls", "other": "Other work"}


def _phase(pid, name):
    t = _TIMES.setdefault(pid, {"last": None, "phase": "other", "acc": {}, "saved": 0, "now": "other"})
    t["now"] = name


def _timed_step(p):
    """One step of a pull, timed: the step's own time goes to what it did, the gap since its last step to what it was
    waiting on. Saved with the pull every half minute."""
    pid = p["id"]
    t = _TIMES.get(pid)
    if t is None:
        old = json.loads(p.get("time_json") or "{}") or {}
        t = _TIMES[pid] = {"last": None, "phase": "other", "acc": dict(old), "saved": time.time(), "now": "other"}
    start = time.time()
    if t["last"] is not None:
        gap = max(0.0, start - t["last"])
        t["acc"][t["phase"]] = t["acc"].get(t["phase"], 0.0) + min(gap, 600.0)
    t["now"] = "other"
    try:
        _guarded_step(p)
    finally:
        end = time.time()
        ph = t["now"]
        t["acc"][ph] = t["acc"].get(ph, 0.0) + (end - start)
        t["last"], t["phase"] = end, (ph if ph in ("wait", "icypeas", "prospeo") else ("turns" if _RUNNING[0] > 1 else "wait"))
        if end - t["saved"] >= 30 or (db.get_pull(pid) or {}).get("status") in ("done", "failed"):
            t["saved"] = end
            db.update_pull(pid, time_json=json.dumps({k: round(v, 1) for k, v in t["acc"].items()}))


def _guarded_step(p):
    try:
        step(p)
        if p["errors_in_row"]:
            db.update_pull(p["id"], errors_in_row=0)
    except seamless.SeamlessError as e:
        n = (db.get_pull(p["id"])["errors_in_row"] or 0) + 1
        db.update_pull(p["id"], errors_in_row=n, error=f"Seamless: {e}")
        if e.code in ("badKey", "missingLicense") or n >= cfg.ERROR_PAUSE_AFTER:
            db.update_pull(p["id"], status="paused", pause_kind="errors", error=f"Paused: {e}")
    except PullError as e:
        db.update_pull(p["id"], status="paused", pause_kind="error", error=f"Paused: {e}")
    except Exception:                                    # noqa: BLE001 - 2.8: one pull's problem never stops the others
        import logging
        logging.exception("pull %s step failed", p["id"])
        if cfg.MAX_PULLS_AT_ONCE <= 1:
            raise
    return True


def step(p):
    pid = p["id"]
    if p["status"] != "running":
        return
    if not p["started_at"]:
        _start(p)
        p = db.get_pull(pid)
    _poll(p)
    p = db.get_pull(pid)
    _free_fill_unconfirmed(p)
    st = counts(pid)
    hit = hit_rate(pid)
    expected = st["emails"] + st["pending"] * hit
    if st["emails"] >= p["target"]:
        if st["pending"]:
            return _wait(p, st)
        return _finish(p, f"Reached your target: {st['emails']:,} emails.")
    if p["stopping"]:
        if st["pending"]:
            return _wait(p, st)
        return _finish(p, "Stopped by you.")
    if expected >= p["target"]:
        return _wait(p, st)                       # enough is on its way: don't pay for more yet
    if not cfg.SPENDING_ENABLED:
        db.update_pull(pid, status="paused", pause_kind="spending",
                       error="Paused: spending is switched off (SPENDING_ENABLED=0 in .env).")
        return
    # 2.9: Prospeo fills in people Seamless had no usable email for (charged only when a verified email is found);
    # 2.5: Icypeas, if it is still switched on, only after Prospeo has answered for that person
    pro_busy = _pro_tick(p, math.ceil(p["target"] - expected))
    if pro_busy:
        _phase(pid, "prospeo")
    icy_busy = _icy_tick(p, math.ceil(p["target"] - expected))
    if icy_busy and not pro_busy:
        _phase(pid, "icypeas")
    icy_busy = icy_busy or pro_busy
    enrich = p.get("mode") == "enrich"
    if credits_left(p) < 1:
        if enrich and st["kept"]:
            return _enrich_without_seamless(pid, f"Not looked up in Seamless: this enrichment's max of "
                                                 f"{p['max_credits']:,} Seamless credits was reached.")
        if st["pending"]:
            return _wait(p, st)
        if icy_busy:
            return                                   # Icypeas answers on their way
        return _finish(p, f"Reached your max of {p['max_credits']:,} credits with {st['emails']:,} emails.")
    if cfg.PAUSE_BELOW_EMAIL_RATE and not p["rate_ack"] and st["researched"]:
        # The first batch is a small test: check the email rate before spending more on research.
        if st["pending"]:
            return _wait(p, st)
        r = db.q1(f"""SELECT COUNT(*) n, SUM(CASE WHEN {DELIVERABLE} THEN 1 ELSE 0 END) e FROM contacts
                      WHERE pull_id=? AND state IN ('done','no_email','failed') AND filled_free=0 AND {NOT_GUESSED}""",
                    (pid,))
        # 2.2: judge the email rate on at least 10 people paid for (guessing can make the first batches tiny)
        if r["n"] >= 10:
            db.update_pull(pid, rate_ack=1)
        if r["n"] >= 10 and 100.0 * (r["e"] or 0) / r["n"] < cfg.PAUSE_BELOW_EMAIL_RATE:
            db.update_pull(pid, status="paused", pause_kind="low_rate", error=(
                f"Paused: only {r['e'] or 0} of the first {r['n']} people researched had an email "
                f"({100.0 * (r['e'] or 0) / r['n']:.0f}%, below PAUSE_BELOW_EMAIL_RATE={cfg.PAUSE_BELOW_EMAIL_RATE}%). "
                f"Each person researched costs 1 credit whether or not an email is found. Resume to carry on anyway, "
                f"or Stop and change the filters (fresher records, other countries or sizes)."))
            return
    if _wait_for_verifier(p, st):
        return                                       # 2.8.4: don't pay Seamless for people a guess could find
    need_people = max(1, math.ceil((p["target"] - expected) / hit))
    batch = min(cfg.RESEARCH_BATCH, need_people)
    if enrich:
        batch = min(cfg.RESEARCH_BATCH, max(1, st["kept"]))     # 2.3: everyone in your file is looked up
    if not st["researched"] and cfg.FIRST_BATCH:
        batch = min(batch, cfg.FIRST_BATCH)
    if enrich:
        if st["kept"]:
            if not cfg.ENRICH_USE_SEAMLESS:
                return _enrich_without_seamless(pid, "Not looked up in Seamless (ENRICH_USE_SEAMLESS=0).")
            if not _research(p, min(batch, st["kept"])) and not st["pending"]:
                db.update_pull(pid, error="Waiting: nothing could be sent to Seamless this step.")
            return
        if st["pending"]:
            return _wait(p, st)
        if icy_busy:
            return
        return _finish(p, f"Done: {st['emails']:,} of the {p['target']:,} people in your file have an email.")
    sl, group_want, hold = _pick_slice(p, hit)
    # 2.2: reopen companies only once every answer is back, so they're searched together in one go (one search
    # for many companies costs far less than one per company)
    if not sl and p.get("mode") == "companies" and not st["kept"] and not st["pending"] and _reopen_companies(p):
        sl = _current_slice(pid)
    kept, allow = st["kept"], None
    if p.get("mode") in (None, "", "filters"):
        allow = _research_allowance(p, hit)              # 2.7: an even split pays only for each group's share
        if allow is not None:
            kept = sum(allow.values())
    if kept >= batch or (kept and not sl):
        if _research(p, min(batch, kept), allow) or not sl:
            return
    if hold:
        return                                           # 2.7: every group has enough found or on its way
    if sl:
        want = need_people - kept
        if group_want is not None:
            want = min(want, group_want)                    # 2.7: only this group's share
        return _search(p, sl, want, hit)
    if st["pending"]:
        return _wait(p, st)
    if icy_busy:
        return                                       # Icypeas answers on their way
    # 2.9: Seamless has no more people: search Prospeo's database for the companies that are still short
    if _pro_search_step(p, p["target"] - st["emails"]):
        return
    # 2.5: then Icypeas's, if it is still switched on
    if _icy_search_step(p, p["target"] - st["emails"]):
        return
    used = ""
    if db.q1("SELECT 1 x FROM prospeo_log WHERE pull_id=? AND result='search' LIMIT 1", (pid,)):
        used = (f" or Prospeo (Seamless was searched first and had {st['seen']:,} new people; Prospeo's search found "
                f"{st['pro_seen']:,} more)")
    elif db.q1("SELECT 1 x FROM icypeas_log WHERE pull_id=? AND result='search' LIMIT 1", (pid,)):
        used = " or Icypeas"
        used += (f" (Seamless was searched first and had {st['seen']:,} new people; Icypeas's search found "
                 f"{st['icy_seen']:,} more)")
    return _finish(p, f"Seamless{used} has no more new people for these filters: {st['emails']:,} of "
                      f"{p['target']:,} when it finished (late answers can still add a few). Widen the filters (more titles, countries or sizes) to get more.")


def _start(p):
    pid = p["id"]
    _plan(p)
    guess.backfill()                                     # free: email formats from everything you already have
    if verifier.key() and cfg.EMAIL_GUESSING:
        try:
            verifier.refresh_credits()                   # free
        except verifier.VerifierError:
            pass
    balances = {}
    for a in accounts.ordered_for(p["account_choice"]):
        try:
            bal = seamless.test_connection(a)            # free: fresh balance before spending anything
            memory.sync_saved(accounts.get(a["id"]))     # free: people already researched in Seamless
        except seamless.SeamlessError as e:
            db.x("UPDATE accounts SET last_error=? WHERE id=?", (str(e), a["id"]))
            continue
        balances[str(a["id"])] = {"name": a["name"], "before": bal, "after": None}
    db.update_pull(pid, started_at=NOW(), balances=balances)


MV_WAIT_NOTE = "Waiting for MillionVerifier"


def _wait_for_verifier(p, st):
    """2.8.4: MillionVerifier is paused for a short while after errors. Before 2.8.4 every person was then paid for
    in Seamless, even where a free guess would have found the email. Now the pull waits for it (up to
    GUESS_WAIT_FOR_VERIFIER_MINUTES in all), as long as someone kept could still be guessed. True = wait this step."""
    pid = p["id"]
    k = f"mvwait:{int(pid)}"
    started = db.get_meta(k)

    def done():
        if started is not None:
            db.set_meta(k, None)
        if (p.get("error") or "").startswith(MV_WAIT_NOTE):
            db.update_pull(pid, error=None)
        return False

    mins = cfg.GUESS_WAIT_FOR_VERIFIER_MINUTES
    if not st["kept"] or mins <= 0 or not cfg.EMAIL_GUESSING or not verifier.key():
        return done()
    r = verifier._row() or {}
    if not r.get("enabled", 1) or (r.get("paused_until") or 0) <= NOW() or r.get("pause_reason") != "errors":
        return done()
    if not db.q1("SELECT 1 x FROM contacts WHERE pull_id=? AND state='kept' AND COALESCE(guess_done,0)=0 "
                 "AND COALESCE(domain,'')!='' LIMIT 1", (pid,)):
        return done()                                # nobody kept could be guessed anyway
    if started is None:
        started = NOW()
        db.set_meta(k, started)
    if NOW() - started > mins * 60:
        if not (p.get("error") or "").startswith("MillionVerifier stayed"):
            db.update_pull(pid, error=f"MillionVerifier stayed paused for more than {mins} minutes, so people are "
                                      f"paid for in Seamless as usual until it works again.")
        return False
    _phase(pid, "wait")
    left = max(1, math.ceil(((r.get("paused_until") or NOW()) - NOW()) / 60))
    db.update_pull(pid, error=f"{MV_WAIT_NOTE} (it had errors; it retries by itself in about {left} min). Nobody "
                              f"is paid for in Seamless meanwhile where a free guess could find the email "
                              f"(GUESS_WAIT_FOR_VERIFIER_MINUTES={mins}).")
    return True


def _wait(p, st):
    """Only answers are outstanding. Give up on slow ones after RESEARCH_WAIT_MINUTES (late answers still count)."""
    _phase(p["id"], "wait")
    oldest = db.q1("SELECT MIN(created_at) t FROM research_requests WHERE pull_id=? AND resolved_at IS NULL",
                   (p["id"],))["t"]
    if oldest and NOW() - oldest > cfg.RESEARCH_WAIT_MINUTES * 60:
        _give_up(p["id"], f"Seamless took more than {cfg.RESEARCH_WAIT_MINUTES} minutes to answer.")


def _finish(p, reason):
    pid = p["id"]
    now = NOW()
    _settle_unmatched(pid)
    if p.get("stopping") or (reason or "").startswith("Stopped by you"):
        db.x("UPDATE contacts SET state='no_email', research_message=?, resolved_at=? WHERE pull_id=? AND state='pkept'",
             ("Found by Icypeas's search; the pull was stopped before its email was looked up (nothing charged).",
              now, pid))
    if p.get("mode") == "enrich":                       # 2.3: rows from your file are never banked for other pulls
        db.x("UPDATE contacts SET state='no_email', research_message=?, resolved_at=? WHERE pull_id=? AND state='kept'",
             ("Not looked up: the enrichment was stopped before its turn.", now, pid))
    left = db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state='kept'", (pid,))["n"]
    # Found but not needed: keep them for the next pull with the same filters (no search needed then).
    db.x("UPDATE contacts SET state='banked', banked_at=? WHERE pull_id=? AND state='kept'", (now, pid))
    bal = dict(p.get("balances") or {})
    for aid, b in bal.items():
        a = accounts.get(int(aid))
        if a:
            b["after"] = a["balance"]
    db.update_pull(pid, status="done", finished_at=now, stop_reason=reason + (
        f" {left:,} people found but not needed are kept for your next pull with these filters." if left else ""),
        balances=bal, stopping=0, error=None, pause_kind=None)
    db.x("UPDATE pull_slices SET state=CASE WHEN state IN ('todo','scanning') THEN 'left' ELSE state END WHERE pull_id=?",
         (pid,))


def _settle_unmatched(pid):
    """People paid for whose answer couldn't be matched safely, or never came: free lookup in saved contacts."""
    rows = db.q("""SELECT c.* FROM contacts c WHERE c.pull_id=? AND (c.state='timed_out' OR (c.state='queued' AND NOT
                   EXISTS (SELECT 1 FROM research_requests r WHERE r.contact_id=c.id AND r.resolved_at IS NULL)))""",
                (pid,))
    if not rows:
        return
    for aid in {r["account_id"] for r in rows}:
        acct = accounts.get(aid)
        if acct:
            try:
                memory.sync_saved(acct, force=True)
            except seamless.SeamlessError:
                pass
    for c in rows:
        rec = memory.saved_match(c["account_id"], c["name"], c["company"], c["li_url"])
        if rec:
            _apply_contact(c, rec, "done", "Filled in free from your Seamless saved contacts.", free=True)
        elif c["state"] == "queued":
            db.x("UPDATE contacts SET state='no_email', research_message=? WHERE id=?",
                 ("Seamless's answer couldn't be matched to this person safely, and no saved contact was found.",
                  c["id"]))


# ================================================================ searching
def _keep_rate(pid, sl, scan):
    if sl["rows"] >= 20:
        return max(0.05, sl["kept"] / sl["rows"])
    if scan and scan["rows"] >= 20:
        return max(0.05, scan["kept"] / scan["rows"])
    r = db.q1("SELECT COUNT(*) n, SUM(CASE WHEN state!='skipped' THEN 1 ELSE 0 END) k FROM contacts WHERE pull_id=?",
              (pid,))
    if r["n"] >= 20:
        return max(0.05, (r["k"] or 0) / r["n"])
    return 0.6


def _claim_bank(p, acct, sl):
    """People an earlier pull found (same filters, same account) but didn't need: use them first, free."""
    since = NOW() - cfg.BANK_DAYS * 86400
    rows = db.q("""SELECT * FROM contacts WHERE state='banked' AND account_id=? AND skey=? AND banked_at>=?
                   ORDER BY id LIMIT 500""", (acct["id"], sl["skey"], since))
    if not rows:
        return 0
    block = memory.Blocklist()
    taken = 0
    for c in rows:
        reason = _recheck(c, block)
        if reason:
            db.x("UPDATE contacts SET state='skipped', skip_reason=?, skip_kind='recheck', pull_id=? WHERE id=?",
                 (reason, p["id"], c["id"]))
            continue
        cap_reason = _company_cap(p, c["company"], c["domain"])
        if cap_reason:
            continue                                    # stays in the bank for another pull
        db.x("UPDATE contacts SET pull_id=?, slice_id=?, state='kept', banked_at=NULL WHERE id=?",
             (p["id"], sl["id"], c["id"]))
        taken += 1
    if taken:
        db.x("UPDATE pull_slices SET note=? WHERE id=?",
             (f"{taken} found earlier used first (no search credits)", sl["id"]))
    return taken


def _search(p, sl, want_people, hit):
    pid = p["id"]
    acct = _pick_account(p, 1)
    if not acct:
        db.update_pull(pid, status="paused", pause_kind="account",
                       error="Paused: no Seamless account has credits to spare (balance above ACCOUNT_RESERVE and "
                             "within its monthly budget). Top up, raise the budget in .env, or add another account.")
        return
    if acct["id"] != p["current_account_id"]:
        db.update_pull(pid, current_account_id=acct["id"])
    if sl["state"] == "todo":
        db.x("UPDATE pull_slices SET state='scanning' WHERE id=?", (sl["id"],))
    # People found earlier (same filters, this account) but not needed: use them first, in every slice.
    taken = 0
    for other in db.q("SELECT * FROM pull_slices WHERE pull_id=? ORDER BY idx", (pid,)):
        taken += _claim_bank(p, acct, other)
    if taken:
        return
    room = _room(p, acct)
    if room is not None and room < 1:
        return
    body = _slice_body(p, sl)
    scan = db.q1("SELECT * FROM scan_state WHERE account_id=? AND skey=?", (acct["id"], sl["skey"]))
    if scan and scan["exhausted_at"] and not scan["next_token"] and scan["exhausted_at"] >= (p.get("created_at") or 0):
        # 2.8: another pull with the same filters, running at the same time, has just reached the end of this list:
        # don't search it again from the top (that would only show people already taken)
        db.x("UPDATE pull_slices SET state='done', note=? WHERE id=?",
             ("scanned to the end by a pull with the same filters running at the same time", sl["id"]))
        return
    twin = db.q1("""SELECT s.note FROM pull_slices s JOIN pulls p ON p.id=s.pull_id WHERE s.skey=? AND s.pull_id!=?
                    AND s.state='expensive' AND p.status IN ('running','paused','queued') AND p.current_account_id=?
                    LIMIT 1""", (sl["skey"], pid, acct["id"]))
    if twin:
        # 2.8: a pull with the same filters running now found new people here too costly: so would this one
        db.x("UPDATE pull_slices SET state='expensive', note=? WHERE id=?",
             ("left for later: a pull with the same filters running at the same time found it too costly here",
              sl["id"]))
        return
    _phase(pid, "search")
    fresh_note = None
    if cfg.FRESH_RESCAN and scan and scan["exhausted_at"] and not scan["next_token"]:
        since = _iso(scan["exhausted_at"] - 86400)
        if since > body.get("lastModifiedAfter", ""):
            body["lastModifiedAfter"] = since
            fresh_note = f"only people updated since {time.strftime('%d %b', time.gmtime(scan['exhausted_at']))}"
    body_hash = _hash(body)
    token = scan["next_token"] if scan and scan["body_hash"] == body_hash else None
    if not scan:
        db.x("""INSERT INTO scan_state(account_id,skey,body_hash,started_at,updated_at) VALUES(?,?,?,?,?)""",
             (acct["id"], sl["skey"], body_hash, NOW(), NOW()))
    elif scan["body_hash"] != body_hash:
        db.x("UPDATE scan_state SET body_hash=?, next_token=NULL, started_at=?, updated_at=? WHERE account_id=? AND skey=?",
             (body_hash, NOW(), NOW(), acct["id"], sl["skey"]))
    scan = db.q1("SELECT * FROM scan_state WHERE account_id=? AND skey=?", (acct["id"], sl["skey"]))
    keep = _keep_rate(pid, sl, scan)
    limit = min(cfg.PAGE_SIZE, max(10, _ceil10(want_people / keep * 1.15)))
    if room is not None:
        limit = min(limit, room * max(1, cfg.SEAMLESS_SEARCH_ROWS_PER_CREDIT))    # 2.8.3: 1 credit per 50 shown
    limit = max(1, int(limit))
    try:
        rows, sup, credits = seamless.search_contacts(body, limit, token, acct, pid,
                                                      note=f"search: {sl['label']}")
    except seamless.SeamlessError as e:
        if e.code == "bad_request" and token:
            # Seamless no longer accepts the saved position: start this slice from the top (memory skips repeats).
            db.x("UPDATE scan_state SET next_token=NULL, body_hash=? WHERE account_id=? AND skey=?",
                 ("restart", acct["id"], sl["skey"]))
            db.x("UPDATE pull_slices SET note=? WHERE id=?", ("saved position expired; started from the top", sl["id"]))
            return
        if e.code == "insufficientCredits":
            seamless.test_connection(acct)           # refresh the balance; the next step picks another account
            return
        raise
    kept = _store_rows(p, acct, sl, rows)
    more = bool(sup.get("isMore") or sup.get("nextToken")) and bool(rows)
    nxt = sup.get("nextToken") if more else None
    now = NOW()
    db.x("""UPDATE scan_state SET next_token=?, exhausted_at=CASE WHEN ? THEN exhausted_at ELSE ? END,
            pages=pages+1, rows=rows+?, kept=kept+?, updated_at=? WHERE account_id=? AND skey=?""",
         (nxt, 1 if more else 0, now, len(rows), kept, now, acct["id"], sl["skey"]))
    recent = json.loads(sl["recent_json"] or "[]")[-(cfg.MOVE_ON_PAGES - 1):] if cfg.MOVE_ON_PAGES > 1 else []
    recent.append({"rows": len(rows), "kept": kept, "credits": credits})
    state, note = "scanning", fresh_note
    total = sup.get("total")
    if not more:
        state = "done"
        note = "scanned to the end" + (f" ({fresh_note})" if fresh_note else "")
    elif cfg.MOVE_ON_PAGES and len(recent) >= cfg.MOVE_ON_PAGES:
        k = sum(r["kept"] for r in recent)
        cr = sum(r["credits"] for r in recent)
        cost = cr / (k * hit) if k else float("inf")
        if cost > cfg.MOVE_ON_SEARCH_COST:
            state = "expensive"
            note = (f"left for later: the last {len(recent)} pages kept {k} of {sum(r['rows'] for r in recent)} "
                    f"(mostly people you already have)")
    doms = _slice_domains(sl)
    new_slice = None
    if doms is not None and state == "scanning":
        cap = p["max_per_company"] or 0
        full = [d for d in doms if _company_full(pid, d, cap)]
        rest = [d for d in doms if d not in full]
        if full and not rest:
            state, note = "done", "every company in this batch has enough people"
            _remember_full(pid, full)
        elif full and _slice_gen(sl) < cfg.RESLICE_MAX_TIMES and _worth_reslicing(pid, sl, rows, full, rest, total, doms):
            state = "done"
            others = "the other one is" if len(rest) == 1 else f"the other {len(rest)} are"
            note = f"{len(full)} of {len(doms)} companies have enough people; {others} searched again on their own"
            new_slice = rest
            _remember_full(pid, full)
    db.x("""UPDATE pull_slices SET state=?, pages=pages+1, rows=rows+?, kept=kept+?, search_credits=search_credits+?,
            recent_json=?, note=COALESCE(?, note), total=COALESCE(?, total) WHERE id=?""",
         (state, len(rows), kept, credits, json.dumps(recent), note, total, sl["id"]))
    if new_slice:
        body2 = dict(F.search_body(p["filters"]), companyDomain=new_slice)
        db.x("INSERT INTO pull_slices(pull_id,idx,label,size_value,skey,note) VALUES(?,?,?,?,?,?)",
             (pid, sl["idx"] + 1, f"{sl['label'].split(' · ')[0]} · {len(new_slice)} still to fill",
              json.dumps({"domains": new_slice, "gen": _slice_gen(sl) + 1}), _hash(body2),
              "searched again without the companies that already have enough people"))


def _worth_reslicing(pid, sl, rows, full, rest, total, doms):
    """2.2: search again without the full companies only when that saves more search rows than it costs. Searching
    again starts Seamless's results from the top, so the people already seen at the other companies are shown (and
    charged) once more; leaving the full companies in means paying for their remaining people."""
    if not cfg.RESLICE_SMART or total is None:
        return 100.0 * len(full) / len(doms) >= cfg.RESLICE_FULL_SHARE and _slice_gen(sl) < 3
    seen = (sl["rows"] or 0) + len(rows)
    remaining = max(0, int(total) - seen)
    full_set = set(full)

    def is_full(d):
        d = db.norm_domain(d)
        return any(d == f or d.endswith("." + f) for f in full_set)
    # Cost: everyone already seen at the other companies is shown (and charged) again.
    n_rest = sum(1 for r in db.q("SELECT domain FROM contacts WHERE slice_id=?", (sl["id"],)) if not is_full(r["domain"]))
    # Saving: rows of full companies we'd page through while collecting the people the other companies still need.
    # Judged by the latest page: the mix changes as small companies run out of people.
    last = [r.get("domain") or r.get("companyDomain") for r in rows]
    last = [d for d in last if d]
    share_full = sum(1 for d in last if is_full(d)) / max(1, len(last))
    cap = (db.q1("SELECT max_per_company m FROM pulls WHERE id=?", (pid,)) or {}).get("m") or 0
    slots = sum(max(0, cap - _good_at(pid, d)) for d in rest) if cap else remaining
    # When most of the page is full companies, the others' people are further down: assume they can fill their slots.
    wanted = min(slots, remaining if share_full >= 0.5 else remaining * (1 - share_full))
    wasted = wanted * share_full / max(0.05, 1 - share_full)
    return wasted > n_rest + 10


def _slice_gen(sl):
    try:
        return int((json.loads(sl["size_value"] or "{}") or {}).get("gen", 0))
    except (ValueError, AttributeError, TypeError):
        return 0


def _listed_count(pid, domain):
    return db.q1("""SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state IN ('kept','queued','pkept','done','unconfirmed',
                    'timed_out','no_email','failed') AND (domain=? OR domain LIKE ?)""", (pid, domain, "%." + domain))["n"]


def _good_at(pid, domain):
    """People at a listed company who have an email or are still being looked up."""
    r = db.q1(f"""SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND (state IN ('kept','queued','pkept','unconfirmed','timed_out')
                  OR ({DELIVERABLE}) OR icy_state='asked') AND (domain=? OR domain LIKE ?)""",
              (pid, domain, "%." + domain))
    return int(r["n"] or 0)


def _company_full(pid, domain, cap):
    """2.2: a company on your list has enough people when `cap` of them have an email or are still being looked up.
    Someone who came back without an email doesn't count, so the company can get another person, but never more than
    cap + EXTRA_TRIES_PER_COMPANY people paid for in total."""
    if not cap:
        return False
    r = db.q1(f"""SELECT SUM(CASE WHEN state IN ('kept','queued','pkept','unconfirmed','timed_out') OR ({DELIVERABLE})
                  OR icy_state='asked' THEN 1 ELSE 0 END) good, COUNT(*) tried FROM contacts WHERE pull_id=? AND state IN
                  ('kept','queued','pkept','done','unconfirmed','timed_out','no_email','failed') AND (domain=? OR domain LIKE ?)""",
              (pid, domain, "%." + domain))
    return int(r["good"] or 0) >= cap or int(r["tried"] or 0) >= cap + max(0, cfg.EXTRA_TRIES_PER_COMPANY)


def _remember_full(pid, domains):
    """Companies left out of the search because they were full: searched again if one of their people then has no
    email (each company once)."""
    if not domains:
        return
    m = db.get_meta(f"excluded_full:{pid}") or {"ex": [], "reopened": []}
    m["ex"] = sorted(set(m["ex"]) | set(domains))
    db.set_meta(f"excluded_full:{pid}", m)


def _reopen_companies(p):
    """2.2: a company that was full but lost a person (no email found) goes back into the search, once."""
    pid = p["id"]
    m = db.get_meta(f"excluded_full:{pid}")
    if not m:
        return False
    cap = p["max_per_company"] or 0
    cand = [d for d in m["ex"] if d not in m["reopened"] and not _company_full(pid, d, cap)]
    if not cand:
        return False
    m["reopened"] = sorted(set(m["reopened"]) | set(cand))
    db.set_meta(f"excluded_full:{pid}", m)
    body = dict(F.search_body(p["filters"]), companyDomain=cand[:100])
    last = db.q1("SELECT MAX(idx) i FROM pull_slices WHERE pull_id=?", (pid,))["i"] or 0
    db.x("INSERT INTO pull_slices(pull_id,idx,label,size_value,skey,note) VALUES(?,?,?,?,?,?)",
         (pid, last + 1, f"{len(cand)} compan{'y' if len(cand) == 1 else 'ies'} searched again",
          json.dumps({"domains": cand[:100], "gen": cfg.RESLICE_MAX_TIMES}), _hash(body),
          "someone there had no email, so another person is looked for"))
    return True


def _row_email(r):
    for k in ("email", "email1", "workEmail", "contactEmail", "businessEmail"):
        e = db.norm_email(r.get(k))
        if e:
            return e
    return None


def _parse_row(r):
    name = (r.get("name") or r.get("fullName") or f"{r.get('firstName') or ''} {r.get('lastName') or ''}").strip()
    first, last = r.get("firstName"), r.get("lastName")
    if not first and name:
        bits = name.split()
        first, last = bits[0], " ".join(bits[1:])
    ind = r.get("industries") or r.get("industry") or ""
    if isinstance(ind, list):
        ind = ", ".join(str(i) for i in ind)
    return {"sid": r.get("searchResultId"), "name": name, "first_name": first, "last_name": last,
            "title": r.get("title") or r.get("jobTitle") or "", "seniority": r.get("seniority") or "",
            "department": r.get("department") or "", "company": r.get("company") or r.get("companyName") or "",
            "domain": db.norm_domain(r.get("domain") or r.get("companyDomain") or ""),
            "li_url": r.get("liUrl") or r.get("linkedInProfileUrl") or r.get("lIProfileUrl") or "",
            "country": r.get("country") or "", "region": r.get("state") or "", "city": r.get("city") or "",
            "industry": ind, "size": r.get("employeeSizeRange") or r.get("companySize") or "",
            "row_email": _row_email(r)}


def _has_words(text, word):
    t = " " + db.norm(text) + " "
    w = db.norm(word)
    return bool(w) and (" " + w + " ") in t


def _tool_exclude(c, rules):
    for key, field, vals, label in rules:
        v = c.get({"industries": "industry"}.get(field, field)) or ""
        if field in ("title", "company"):
            hit = next((x for x in vals if _has_words(v, x)), None)
        elif field == "domain":
            d = db.norm_domain(v)
            hit = next((x for x in vals if d and (d == db.norm_domain(x) or d.endswith("." + db.norm_domain(x)))), None)
        elif field == "industries":
            have = {db.norm(i) for i in v.split(",")}
            hit = next((x for x in vals if db.norm(x) in have), None)
        else:
            hit = next((x for x in vals if db.norm(x) == db.norm(v)), None)
        if hit:
            return f"Excluded {label.lower()}: {hit}"
    return None


def _company_key(company, domain):
    d = db.norm_domain(domain)
    return "d:" + d if d else ("n:" + db.norm_company(company) if db.norm_company(company) else None)


def _company_cap(p, company, domain):
    cap = p["max_per_company"] or 0
    if not cap:
        return None
    ck = _company_key(company, domain)
    if not ck:
        return None
    if ck.startswith("d:"):
        n = db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state IN ('kept','queued','pkept','done','unconfirmed',"
                  "'timed_out','no_email','failed') AND domain=?", (p["id"], ck[2:]))["n"]
    else:
        n = sum(1 for r in db.q("SELECT company FROM contacts WHERE pull_id=? AND state IN ('kept','queued','done',"
                                "'unconfirmed','timed_out','no_email','failed') AND (domain IS NULL OR domain='')",
                                (p["id"],)) if db.norm_company(r["company"]) == ck[2:])
    return f"More than {cap} at this company" if n >= cap else None


def _recheck(c, block):
    """Right before paying (and when using people found earlier): already pulled? on do-not-pull?"""
    keys = db.person_keys(c["name"], c["company"], c["li_url"], c.get("row_email"))
    hit = memory.find(keys)
    if hit:
        what, how = memory.why_seen(hit)
        return f"{what.capitalize()} ({how})"
    return block.reason(c["name"], c["company"], c["domain"], c["li_url"], c.get("row_email"))


def _store_rows(p, acct, sl, rows):
    """Check every person on the page and keep only the ones worth paying for. Returns how many were kept."""
    pid = p["id"]
    f = p["filters"]
    rules = F.tool_excludes(f)
    block = memory.Blocklist()
    kept = 0
    now = NOW()
    page_keys = _pull_keys(pid)
    others = _other_pull_keys(pid)              # 2.8: people another pull running now has already reserved
    listed_mode = p.get("mode") == "companies"
    parsed = [_parse_row(r) for r in rows]
    if listed_mode:
        parsed.sort(key=lambda c: guess.seniority_rank(c["seniority"], c["title"]))
    for c in parsed:
        if not c["sid"]:
            continue
        keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
        reason = kind = None
        if keys and page_keys & set(keys):
            reason, kind = "Same person twice in Seamless's results", "dup"
        if not reason and keys and others:
            hit_pull = next((others[k] for k in keys if k in others), None)
            if hit_pull:
                reason, kind = f"Already in pull #{hit_pull}, running at the same time", "other_pull"
        listed_dom = CO.listed(pid, c["domain"]) if listed_mode else None
        if not reason and listed_mode and not listed_dom:
            reason, kind = "Not one of your companies", "not_listed"
        if not reason:
            hit = memory.find(keys)
            if hit:
                what, how = memory.why_seen(hit)
                reason = f"{what.capitalize()} ({how})"
                kind = "seamless" if hit["source"] == "seamless" else ("mem_email" if hit["key"].startswith("em:")
                                                                     else "mem_other")
        if not reason:
            reason = block.reason(c["name"], c["company"], c["domain"], c["li_url"], c["row_email"])
            kind = "dnp" if reason else None
        if not reason:
            reason = _tool_exclude(c, rules)
            kind = "exclude" if reason else None
        if not reason and f.get("requireLinkedIn") and not db.norm_li(c["li_url"]):
            reason, kind = "No LinkedIn profile", "no_li"
        if not reason and cfg.REQUIRE_COMPANY_WEBSITE and not c["domain"]:
            reason, kind = "No company website", "no_site"
        if not reason:
            if listed_dom:
                cap = p["max_per_company"] or 0
                reason = f"More than {cap} at this company" if _company_full(pid, listed_dom, cap) else None
            else:
                reason = _company_cap(p, c["company"], c["domain"])
            kind = "cap" if reason else None
        if not reason and cfg.SKIP_NO_EMAIL_SERVER and c["domain"] and dnscheck.has_mail_server(c["domain"]) == "no":
            reason, kind = "Company domain can't receive email", "no_mx"
        page_keys.update(keys)
        if c["row_email"] and c["domain"]:
            guess.learn(c["first_name"], c["last_name"], c["row_email"], c["domain"], "search")   # free
        state = "skipped" if reason else "kept"
        kept += 0 if reason else 1
        db.x("""INSERT INTO contacts(pull_id,account_id,slice_id,skey,sid,state,skip_reason,skip_kind,name,first_name,
                last_name,title,seniority,department,company,domain,li_url,country,region,city,industry,size,row_email,
                created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (pid, acct["id"], sl["id"], sl["skey"], c["sid"], state, reason, kind, c["name"], c["first_name"],
              c["last_name"], c["title"], c["seniority"], c["department"], c["company"], c["domain"], c["li_url"],
              c["country"], c["region"], c["city"], c["industry"], c["size"], c["row_email"], now))
    return kept


def _other_pull_keys(pid):
    """2.8: {memory key: pull id} for the people other pulls running now have kept or are paying for. Whoever keeps a
    person first has them; the other pulls skip them, so two pulls never pay for the same person (people already paid
    for are in memory anyway)."""
    out = {}
    for r in db.q("""SELECT c.pull_id, c.name, c.company, c.li_url, c.row_email FROM contacts c JOIN pulls p ON p.id=c.pull_id
                     WHERE c.pull_id!=? AND p.status IN ('running','paused','queued')
                     AND c.state IN ('kept','queued','unconfirmed','timed_out')""", (pid,)):
        for k in db.person_keys(r["name"], r["company"], r["li_url"], r["row_email"]):
            out.setdefault(k, r["pull_id"])
    return out


def _pull_keys(pid):
    """Every memory key of the people already in this pull (found on earlier pages), loaded once per page."""
    keys = set()
    for r in db.q("SELECT name, company, li_url, row_email, email FROM contacts WHERE pull_id=? AND state!='skipped'",
                  (pid,)):
        keys.update(db.person_keys(r["name"], r["company"], r["li_url"], r["row_email"] or r["email"]))
    return keys


# ================================================================ researching
def _research(p, n, allow=None):
    """Get emails for up to n kept people: a verified guess where the company's format is known (free in Seamless),
    otherwise Seamless research (1 credit). Returns how many people were handled (0 = nothing could move yet).
    2.7: `allow` = the only kept people that may be paid for (an even split: each group only up to its share)."""
    pid = p["id"]
    only, sgrp, used = "", {}, collections.Counter()
    if allow is not None:
        if not allow:
            return 0
        for r in db.q("SELECT id, grp FROM pull_slices WHERE pull_id=?", (pid,)):
            if r["grp"] in allow:
                sgrp[r["id"]] = r["grp"]
        only = f" AND slice_id IN ({','.join(str(int(i)) for i in sgrp)})" if sgrp else " AND 0"
    by_acct = db.q("SELECT account_id, COUNT(*) n FROM contacts WHERE pull_id=? AND state='kept'" + only +
                   " GROUP BY account_id", (pid,))
    order = [a["id"] for a in accounts.ordered_for(p["account_choice"])]
    by_acct.sort(key=lambda r: (r["account_id"] != p["current_account_id"],
                                order.index(r["account_id"]) if r["account_id"] in order else 99))
    for grp in by_acct:
        acct = accounts.get(grp["account_id"])
        room = _room(p, acct) if acct and acct["enabled"] else 0
        if room is None:
            room = n
        if credits_left(p) < 1:
            return 0
        if room < 1:
            if p.get("mode") == "enrich":
                # 2.3: nothing is banked for an enrichment; these people go to Icypeas (if set up) instead
                _enrich_without_seamless(pid, "Not looked up in Seamless: the account's budget or balance is used up.",
                                         account_id=grp["account_id"])
                continue
            # This account can't pay: keep these people for later (their search IDs belong to this account).
            db.x("UPDATE contacts SET state='banked', banked_at=? WHERE pull_id=? AND state='kept' AND account_id=?",
                 (NOW(), pid, grp["account_id"]))
            continue
        k = min(n, grp["n"])
        cands = db.q("SELECT * FROM contacts WHERE pull_id=? AND state='kept' AND account_id=?" + only + " ORDER BY id LIMIT ?",
                     (pid, acct["id"], max(k * 3, 60)))
        cands.sort(key=lambda c: (guess.seniority_rank(c["seniority"], c["title"]), c["id"]))
        verifier.maybe_refresh()                         # 2.8.4: free; the real balance every few minutes
        guessing, _why = verifier.ready()
        inflight = _domains_in_flight(pid) if guessing else set()
        block = memory.Blocklist()
        if max(1, cfg.GUESS_PARALLEL) > 1 and guessing:
            to_pay, done = _decide_parallel(p, cands, k, room, allow, sgrp, used, inflight, block)
        else:
            to_pay, done = _decide_one_by_one(p, cands, k, room, allow, sgrp, used, guessing, inflight, block)
        if to_pay:
            _phase(pid, "pay")
            _send(p, acct, to_pay[:max(0, min(k - done, room))])
        return done + len(to_pay)
    return 0


def _decide_one_by_one(p, cands, k, room, allow, sgrp, used, guessing, inflight, block):
    """Before 2.8 (and GUESS_PARALLEL=1): each person in turn. Returns (people to pay for, emails found by guessing)."""
    pid = p["id"]
    to_pay, done, checks, learners = [], 0, 0, set()
    for c in cands:
        if done + len(to_pay) >= k or len(to_pay) >= room:
            break
        if allow is not None:                         # 2.7: each group only up to its share
            g = sgrp.get(c["slice_id"])
            if g is None or used[g] >= allow[g]:
                continue
            used[g] += 1
        reason = _recheck(c, block)
        if reason:
            db.x("UPDATE contacts SET state='skipped', skip_reason=?, skip_kind='recheck' WHERE id=?",
                 (reason, c["id"]))
            continue
        d = db.norm_domain(c["domain"])
        if not guessing or c["guess_done"] or not d:
            to_pay.append(c)
            continue
        r = _guess_one(p, c, d, inflight, learners, lambda n: checks < max(1, cfg.GUESS_PER_STEP))
        if r[0] == "defer":
            continue
        checks += r[2]
        if r[0] == "done":
            done += 1
        else:
            to_pay.append(c)
            if r[2]:
                guessing, _why = verifier.ready()    # e.g. MillionVerifier just ran out: stop guessing
    return to_pay, done


def _guess_one(p, c, d, inflight, learners, may_spend):
    """Try to find one person's email by guessing. Returns (outcome, contact, checks used): outcome 'done' (found,
    no Seamless credit), 'pay' (pay Seamless as usual) or 'defer' (try again next step)."""
    pid = p["id"]
    addrs, why_not = guess.plan(c, _namesakes(pid, c))
    if addrs:
        if not may_spend(len(addrs)):
            return "defer", c, 0                      # checked next step, so Pause/Stop answer quickly
        email, note = guess.try_person(c, addrs, pid)
        if email and _recheck(c, memory.Blocklist()) is None:
            _apply_guess(c, email, note, how="format")
            return "done", c, len(addrs)
        db.x("UPDATE contacts SET guess_done=1, guess_note=? WHERE id=?", (note, c["id"]))
        return "pay", c, len(addrs)
    if why_not == "Company's email format not known yet.":
        if d in inflight or d in learners:
            return "defer", c, 0                      # wait for the person already paid for at this company
        learners.add(d)
        # 2.2: try the common full-name formats first (MillionVerifier); pay Seamless only if none exists
        paddrs, _pwhy = guess.probe_plan(c, _namesakes(pid, c))
        if paddrs:
            if not may_spend(len(paddrs) + 1):
                learners.discard(d)
                return "defer", c, 0
            email, note = guess.probe(c, paddrs, pid)
            if email and _recheck(c, memory.Blocklist()) is None:
                _apply_guess(c, email, note, how="probe")
                return "done", c, len(paddrs) + 1
            db.x("UPDATE contacts SET guess_done=1, guess_note=? WHERE id=?",
                 (f"Paid for in Seamless to learn this company's email format ({note}).", c["id"]))
            return "pay", c, len(paddrs) + 1
        db.x("UPDATE contacts SET guess_note=? WHERE id=?",
             ("Paid for in Seamless to learn this company's email format.", c["id"]))
        return "pay", c, 0
    db.x("UPDATE contacts SET guess_done=1, guess_note=? WHERE id=?", (why_not, c["id"]))
    return "pay", c, 0


def _decide_parallel(p, cands, k, room, allow, sgrp, used, inflight, block):
    """2.8: the same decisions as one by one, but the companies are worked on side by side (GUESS_PARALLEL at a
    time). Within one company people still go one after another, in the same order, so what is learned about the
    company (its format, a server that accepts everything, guesses that keep failing) is used exactly as before."""
    pid = p["id"]
    to_pay, lanes, order, taken = [], {}, [], 0
    for c in cands:
        if taken + len(to_pay) >= k or len(to_pay) >= room:
            break
        if allow is not None:
            g = sgrp.get(c["slice_id"])
            if g is None or used[g] >= allow[g]:
                continue
            used[g] += 1
        reason = _recheck(c, block)
        if reason:
            db.x("UPDATE contacts SET state='skipped', skip_reason=?, skip_kind='recheck' WHERE id=?",
                 (reason, c["id"]))
            continue
        d = db.norm_domain(c["domain"])
        if c["guess_done"] or not d:
            to_pay.append(c)
            continue
        if d in lanes or len(lanes) >= max(1, cfg.GUESS_PARALLEL):
            continue                                   # one person per company per step; the rest next step
        lanes[d] = [c]
        order.append(d)
        taken += 1
    if not lanes:
        return to_pay, 0
    _phase(pid, "guess")
    lock = threading.Lock()
    spent = [0]
    budget = max(1, cfg.GUESS_PER_STEP) * max(1, cfg.GUESS_PARALLEL)

    def may_spend(n):
        with lock:
            if spent[0] >= budget:
                return False
            spent[0] += n
            return True

    def lane(d):
        out, learners = [], set()
        for c in lanes[d]:
            ok, _why = verifier.ready()
            if not ok:                                 # MillionVerifier stopped (no credits, errors): pay as usual
                out.append(("pay", c, 0))
                continue
            try:
                out.append(_guess_one(p, c, d, inflight, learners, may_spend))
            except Exception as e:                     # noqa: BLE001 - a failed check = pay Seamless as usual
                db.x("UPDATE contacts SET guess_done=1, guess_note=? WHERE id=?",
                     (f"Couldn't check the guess ({type(e).__name__}).", c["id"]))
                out.append(("pay", c, 0))
        return out

    results = {}
    first, rest = order[0], order[1:]
    results[first] = lane(first)                       # one company first: if MillionVerifier is failing, stop early
    if rest and (verifier._row() or {}).get("errors_in_row", 0) == 0 and verifier.ready()[0]:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(max(1, cfg.GUESS_PARALLEL), len(rest)), thread_name_prefix="guess") as ex:
            for d, out in zip(rest, ex.map(lane, rest)):
                results[d] = out
    else:
        for d in rest:
            results[d] = lane(d)
    done = 0
    for d in order:
        for outcome, c, _n in results[d]:
            if outcome == "done":
                done += 1
            elif outcome == "pay":
                to_pay.append(c)
    return to_pay, done


def _domains_in_flight(pid):
    """Companies where someone in this pull is paid for and their answer (with the email format) is on its way."""
    # 2.8: across every pull running at the same time, so two pulls never learn the same company twice
    if not db.q1("SELECT 1 x FROM research_requests WHERE resolved_at IS NULL AND pull_id IN "
                 "(SELECT id FROM pulls WHERE status IN ('running','paused')) LIMIT 1"):
        return set()                     # nothing is on its way, so nobody should wait
    return {db.norm_domain(r["domain"]) for r in db.q(
        """SELECT DISTINCT c.domain FROM contacts c WHERE c.pull_id IN (SELECT id FROM pulls WHERE status IN
           ('running','paused')) AND c.state='queued' AND c.domain IS NOT NULL
           AND c.domain!='' AND (c.request_id IS NULL OR EXISTS (SELECT 1 FROM research_requests r WHERE
           r.request_id=c.request_id AND r.resolved_at IS NULL))""")}


def _namesakes(pid, c):
    """Is there evidence of a different person with the same name at this company? (Same name, different LinkedIn,
    anywhere in your results, or a known email of someone with this name there.) Then a guess could reach the wrong
    person, so it isn't made."""
    parts = guess.name_parts(c["first_name"], c["last_name"])
    if not parts:
        return False
    d = db.norm_domain(c["domain"])
    mine = db.norm_li(c["li_url"])
    for r in db.q("SELECT first_name, last_name, li_url FROM contacts WHERE domain=? AND id!=?", (d, c["id"])):
        if guess.name_parts(r["first_name"], r["last_name"]) != parts:
            continue
        other = db.norm_li(r["li_url"])
        if mine and other and mine != other:
            return True
    return bool(db.q1("SELECT 1 x FROM email_examples WHERE domain=? AND first=? AND last=?", (d, *parts)))


def _apply_guess(c, email, note, how="format"):
    now = NOW()
    msg = ("Guessed from the company's email format and checked valid by MillionVerifier (no Seamless credit)."
           if how == "format" else "Found by trying the common email formats; MillionVerifier says it exists (no "
                                   "Seamless credit). The company's format is now known for the next people there.")
    db.x("""UPDATE contacts SET state='done', email=?, email_status='valid', email_source='guessed', guess_done=1,
            guess_note=?, guess_how=?, research_status='guessed', research_message=?, resolved_at=? WHERE id=?""",
         (email, note, how, msg, now, c["id"]))
    memory.remember(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]) + ["em:" + email], "pull",
                    c["pull_id"], None, "email")
    guess.learn(c["first_name"], c["last_name"], email, c["domain"], "guess")


# ---------------------------------------------------------------- 2.8.3: what Seamless really charges a person
def _price_key(pid, aid):
    return f"price_ok:{int(pid)}:{int(aid or 0)}"


def _price_known(pid, aid):
    """This pull has already seen this account charge the right price (so lookups go out in full batches)."""
    return bool(db.get_meta(_price_key(pid, aid)))


def _price_reset(pid):
    db.x("DELETE FROM meta WHERE k LIKE ?", (f"price_ok:{int(pid)}:%",))


def _test_batch(p, acct, people):
    """The first lookup of a pull on an account is a small test: a wrong price costs a few credits, not thousands."""
    n = cfg.SEAMLESS_TEST_BATCH
    if n > 0 and not _price_known(p["id"], acct["id"]) and len(people) > n:
        return people[:n]
    return people


def _price_checked(p, acct, price):
    """After a lookup: pause the pull if Seamless took more than the email-only price, else remember it's fine."""
    pid = p["id"]
    if price.get("too_much"):
        _price_reset(pid)
        name = acct.get("name") or "this account"
        db.update_pull(pid, status="paused", pause_kind="price", error=(
            f"Paused: Seamless charged {price['charged']:,} credits for {price['n']} people on {name} "
            f"({price['per_person']} a person) instead of 1 a person for the email only. Usually this means the "
            f"Seamless user is set to Full Contact (email + phone, 6 credits): in Seamless, log in as {name} → "
            f"Settings → Company Settings → Contact Management → Contact Data → Emails only (as the owner, turn on "
            f"'Lock settings for entire org'). Then press Resume: the next lookup is a test of "
            f"{max(1, cfg.SEAMLESS_TEST_BATCH)} people. The people already paid for still come back."))
        import logging
        logging.warning("pull %s paused: Seamless charged %s a person on %s", pid, price["per_person"], name)
        return
    if price.get("n"):
        db.set_meta(_price_key(pid, acct["id"]), {"at": NOW(), "per_person": price.get("per_person")})


def _price_refused(p, err):
    _price_reset(p["id"])
    db.update_pull(p["id"], status="paused", pause_kind="price", error=f"Paused: {err}")


def _send(p, acct, people):
    """2.8.3: when this pull hasn't seen this account's price yet, the first few people go alone as a test; the rest
    follow straight away only if Seamless charged the email-only price for them."""
    if any(not c["sid"] for c in people):
        people = [c for c in people if not c["sid"]]
    first = _test_batch(p, acct, people)
    _send_now(p, acct, first)
    rest = people[len(first):]
    if rest and _price_known(p["id"], acct["id"]) and (db.get_pull(p["id"]) or {}).get("status") == "running":
        _send_now(p, acct, rest)


def _send_now(p, acct, people):
    pid = p["id"]
    if any(not c["sid"] for c in people):
        return _send_clues(p, acct, [c for c in people if not c["sid"]])
    sids = [c["sid"] for c in people]
    before = accounts.get(acct["id"])["balance"]
    price = {}
    try:
        rids = seamless.research_contacts(sids, acct, pid, price=price)
    except seamless.SeamlessError as e:
        if e.code == "emailOnlyRefused":
            return _price_refused(p, e)
        if e.code == "unconfirmed":
            return _unconfirmed(p, acct, people, price.get("before", before), e)
        if e.code == "insufficientCredits":
            seamless.test_connection(acct)
            return
        if e.code == "bad_request":
            # e.g. search IDs Seamless no longer knows (people kept from an earlier pull): nothing was charged.
            db.x(f"UPDATE contacts SET state='skipped', skip_reason=?, skip_kind='expired' WHERE id IN "
                 f"({','.join('?' * len(people))})", ("Seamless no longer knows this search result", *[c["id"] for c in people]))
            return
        raise
    now = NOW()
    same = len(rids) == len(people)
    with db.tx() as con:
        for i, c in enumerate(people):
            con.execute("UPDATE contacts SET state='queued', submitted_at=?, request_id=? WHERE id=?",
                        (now, rids[i] if same else None, c["id"]))
        for i, rid in enumerate(rids):
            con.execute("""INSERT OR IGNORE INTO research_requests(request_id,pull_id,account_id,contact_id,guess_sid,
                           created_at) VALUES(?,?,?,?,?,?)""",
                        (rid, pid, acct["id"], people[i]["id"] if same else None, sids[i] if same else None, now))
    for c in people:
        memory.remember(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]), "pull", pid,
                        acct["id"], "pending")
    _price_checked(p, acct, price)


def _unconfirmed(p, acct, people, before, err):
    """The research call failed in a way that may or may not have charged. Never resend automatically: read the
    balance (free) to find out."""
    pid = p["id"]
    n = len(people)
    ids = [c["id"] for c in people]
    marks = ",".join("?" * n)
    try:
        after = seamless.test_connection(acct)
    except seamless.SeamlessError:
        after = None
    charged = None if (before is None or after is None) else before - after
    if charged == 0:
        # Not charged: the people stay in line and are sent again on the next step.
        db.update_pull(pid, error=f"Seamless didn't take the last research request ({err}); nothing was charged. "
                                  f"Trying again.")
        return
    db.x(f"UPDATE contacts SET state='unconfirmed', submitted_at=? WHERE id IN ({marks})", (NOW(), *ids))
    for c in people:
        memory.remember(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]), "pull", pid,
                        acct["id"], "pending")
    if charged == n:
        db.log_credits(pid, acct["id"], "research", n, after,
                       f"research {n} people (Seamless charged but didn't answer; details fetched free)")
        db.update_pull(pid, error=f"Seamless charged for {n} people but didn't answer. They won't be sent again; "
                                  f"their details are fetched free from your Seamless saved contacts.")
        return
    db.log_credits(pid, acct["id"], "research", charged if charged is not None else n, after,
                   f"research {n} people: Seamless didn't answer; balance change {charged if charged is not None else 'unknown'}")
    db.update_pull(pid, status="paused", pause_kind="unconfirmed", error=(
        f"Paused: Seamless didn't answer a research request for {n} people and the balance doesn't show clearly "
        f"whether it charged. They will NOT be sent again (that could charge twice). Check your Seamless balance, "
        f"then press Resume to carry on with other people."))


def _free_fill_unconfirmed(p):
    """People paid for whose answer never came: fetch their details free from your Seamless saved contacts."""
    rows = db.q("SELECT * FROM contacts WHERE pull_id=? AND state='unconfirmed' AND filled_free=0", (p["id"],))
    if not rows:
        return
    acct = accounts.get(rows[0]["account_id"])
    if acct:
        try:
            memory.sync_saved(acct, force=True)
        except seamless.SeamlessError:
            return
    for c in rows:
        rec = memory.saved_match(c["account_id"], c["name"], c["company"], c["li_url"])
        if rec:
            _apply_contact(c, rec, "done", "Filled in free from your Seamless saved contacts.", free=True)
        else:
            db.x("UPDATE contacts SET state='no_email', filled_free=1, research_message=? WHERE id=?",
                 ("Seamless didn't answer and no saved contact was found.", c["id"]))


# ================================================================ 2.3: enrichment (and 2.5: Icypeas)
def _send_clues(p, acct, people):
    """Enrichment rows: look each person up in Seamless by LinkedIn, or full name + company (1 credit each).
    The answers come back without a search ID; each is checked to be the same person before it's used."""
    pid = p["id"]
    clues = [seamless.clue_for(c) for c in people]
    before = accounts.get(acct["id"])["balance"]
    price = {}
    try:
        rids = seamless.research_clues(clues, acct, pid, price=price)
    except seamless.SeamlessError as e:
        if e.code == "emailOnlyRefused":
            return _price_refused(p, e)
        if e.code == "unconfirmed":
            return _unconfirmed(p, acct, people, price.get("before", before), e)
        if e.code == "insufficientCredits":
            seamless.test_connection(acct)
            return
        if e.code == "bad_request":
            db.x(f"UPDATE contacts SET state='no_email', research_message=? WHERE id IN ({','.join('?' * len(people))})",
                 ("Seamless couldn't take this lookup (not enough details).", *[c["id"] for c in people]))
            return
        raise
    now = NOW()
    same = len(rids) == len(people)
    if p.get("current_account_id") != acct["id"]:
        db.update_pull(pid, current_account_id=acct["id"])
    with db.tx() as con:
        for i, c in enumerate(people):
            con.execute("UPDATE contacts SET state='queued', submitted_at=?, request_id=?, account_id=? WHERE id=?",
                        (now, rids[i] if same else None, acct["id"], c["id"]))
        for i, rid in enumerate(rids):
            con.execute("""INSERT OR IGNORE INTO research_requests(request_id,pull_id,account_id,contact_id,guess_sid,
                           created_at) VALUES(?,?,?,?,?,?)""",
                        (rid, pid, acct["id"], people[i]["id"] if same else None, None, now))
    for c in people:
        memory.remember(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]), "pull", pid,
                        acct["id"], "pending")
    _price_checked(p, acct, price)


def _enrich_without_seamless(pid, why, account_id=None):
    """Enrichment rows Seamless won't be asked about: they go to Icypeas (if set up), else stay without an email."""
    sql = "UPDATE contacts SET state='no_email', research_message=?, resolved_at=? WHERE pull_id=? AND state='kept'"
    args = [why, NOW(), pid]
    if account_id is not None:
        sql += " AND account_id IS ?"
        args.append(account_id)
    db.x(sql, args)


# ================================================================ 2.5: Icypeas (second source)
# People Seamless had no usable email for (and people Icypeas's own search found) wait for an Icypeas lookup.
ICY_ELIGIBLE = ("(state IN ('no_email','failed','pkept') OR (state='done' AND (LOWER(COALESCE(email_status,''))="
                "'invalid' OR dup_email=1)) OR (state='done' AND (email IS NULL OR email='')))")


def _icy_tick(p, need, late=False):
    """One small Icypeas step that never blocks the pull: read the answers of a lookup in progress (free), else start
    a lookup for people waiting. Returns True while Icypeas still has work for this pull (so it isn't finished yet)."""
    pid = p["id"]
    now = NOW()
    jobs = db.q("SELECT * FROM icypeas_jobs WHERE pull_id=? AND done_at IS NULL ORDER BY last_poll_at", (pid,))
    for job in jobs:
        if now - (job["last_poll_at"] or 0) < cfg.ICYPEAS_POLL_SECONDS:
            continue
        _icy_read(p, job, late)
        break
    open_jobs = db.q1("SELECT COUNT(*) n FROM icypeas_jobs WHERE pull_id=? AND done_at IS NULL AND gave_up=0",
                      (pid,))["n"]
    ok, _why = icypeas.ready()
    if not ok or need < 1 or p["stopping"] or (p["status"] != "running" and not late):
        return bool(open_jobs) and ok
    room = icypeas.room(pid)
    if room is not None and room < 1:
        db.x(f"UPDATE contacts SET icy_state='skipped', icy_note=?, state=CASE WHEN state='pkept' THEN 'no_email' "
             f"ELSE state END WHERE pull_id=? AND {ICY_ELIGIBLE} AND COALESCE(icy_state,'') IN ('','retry')",
             (f"Icypeas not asked: this pull reached ICYPEAS_MAX_CREDITS_PER_PULL ({cfg.ICYPEAS_MAX_CREDITS_PER_PULL}).",
              pid))
        return bool(open_jobs)
    rows = db.q(f"SELECT * FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND COALESCE(icy_state,'') IN ('','retry') "
                f"{_after_prospeo()}ORDER BY id LIMIT 500", (pid,))
    n = max(1, min(cfg.ICYPEAS_BATCH, 100, int(room) if room is not None else 500,
                   need * 2 if p.get("mode") != "enrich" else 500))
    batch = _icy_screen(pid, rows, n, p)
    if batch:
        job, why = icypeas.submit(batch, pid, f"Lead Puller {p['name'] or pid}"[:80])
        if job:
            return True
        if why == "error":
            for c in batch:
                db.x("UPDATE contacts SET icy_state=?, icy_note=? WHERE id=?",
                     ("retry" if (c.get("icy_state") or "") == "" else "error",
                      (icypeas.status().get("last_error") or "Icypeas error")[:300], c["id"]))
        return True
    return bool(open_jobs) or bool(db.q1(f"SELECT 1 x FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND "
                                         f"COALESCE(icy_state,'') IN ('','retry') {_after_prospeo()}LIMIT 1", (pid,)))


def _icy_screen(pid, rows, n, p=None):
    """Free checks before asking Icypeas: enough details, not on do-not-pull, not asked in the last 90 days, and the
    company doesn't already have as many people with an email as you asked for."""
    block = memory.Blocklist()
    batch = []
    planned = collections.Counter()
    cap = (p or {}).get("max_per_company") or 0
    for c in rows:
        if len(batch) >= n:
            break
        if cap and c["state"] != "pkept" and p.get("mode") != "enrich":
            d = (CO.listed(pid, c["domain"]) if p.get("mode") == "companies" else None) or db.norm_domain(c["domain"])
            if d:
                have = db.q1(f"SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND (domain=? OR domain LIKE ?) AND "
                             f"(state IN ('kept','queued','pkept','unconfirmed','timed_out') OR ({DELIVERABLE}))",
                             (pid, d, "%." + d))["n"] + db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND "
                                                              "(domain=? OR domain LIKE ?) AND icy_state='asked'",
                                                              (pid, d, "%." + d))["n"] + planned[d]
                if have >= cap:
                    _icy_settle(c, "skipped", "Not looked up in Icypeas: this company already has enough people.")
                    continue
                planned[d] += 1
        keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
        if not icypeas.lookup_input(c):
            _icy_settle(c, "skipped", "Not enough details for Icypeas (needs first + last name and company website).")
            continue
        why = block.reason(c["name"], c["company"], c["domain"], c["li_url"], c["row_email"])
        if why:
            _icy_settle(c, "skipped", why)
            continue
        prev = icypeas.recently_asked(keys)
        if prev and prev["result"] == "found" and prev["email"]:
            _apply_icy(c, prev["email"], "Found by Icypeas earlier (no new charge).")
            continue
        if prev:
            _icy_settle(c, prev["result"], "Asked Icypeas about this person recently: " + (prev["note"] or ""))
            continue
        batch.append(c)
    return batch


def _icy_settle(c, result, note):
    """No Icypeas email for this person (a person found by the search then has no email either)."""
    db.x("UPDATE contacts SET icy_state=?, icy_note=?, state=CASE WHEN state='pkept' THEN 'no_email' ELSE state END, "
         "resolved_at=COALESCE(resolved_at, ?) WHERE id=?", (result, (note or "")[:300], NOW(), c["id"]))
    if c.get("state") == "pkept":
        db.x("UPDATE contacts SET research_message=? WHERE id=?",
             ("Found by Icypeas's search: " + (note or ""), c["id"]))
        memory.remember(db.person_keys(c["name"], c["company"], c["li_url"]), "pull", c["pull_id"], None, "no_email")


def _icy_read(p, job, late=False):
    pid = p["id"]
    now = NOW()
    cs = db.q("SELECT * FROM contacts WHERE icy_job=? AND icy_state='asked' ORDER BY id", (job["job"],))
    if not cs:
        db.x("UPDATE icypeas_jobs SET done_at=? WHERE job=?", (now, job["job"]))
        return
    by_id = {c["id"]: c for c in cs}
    res, finished, unreadable = icypeas.read(job["job"], pid, by_id)
    db.x("UPDATE icypeas_jobs SET polls=polls+1, last_poll_at=? WHERE job=?", (now, job["job"]))
    for cid, (result, email, note) in res.items():
        c = by_id[cid]
        if result == "found" and email:
            _apply_icy(c, email, note)
        elif result == "error":
            db.x("UPDATE contacts SET icy_state=?, icy_note=? WHERE id=?",
                 ("retry" if not c.get("icy_note") else "error", note, cid))
        else:
            _icy_settle(c, "none", note)
    if finished:
        db.x("UPDATE icypeas_jobs SET done_at=? WHERE job=?", (now, job["job"]))
        for c in db.q("SELECT * FROM contacts WHERE icy_job=? AND icy_state='asked'", (job["job"],)):
            _icy_settle(c, "error", "Icypeas's answer for this person couldn't be read (see Accounts → last answers).")
        return
    age = now - (job["created_at"] or now)
    if not job["gave_up"] and age > cfg.ICYPEAS_WAIT_MINUTES * 60:
        db.x("UPDATE icypeas_jobs SET gave_up=1 WHERE job=?", (job["job"],))
    if age > max(1, cfg.ICYPEAS_LATE_DAYS) * 86400:
        db.x("UPDATE icypeas_jobs SET done_at=? WHERE job=?", (now, job["job"]))
        for c in db.q("SELECT * FROM contacts WHERE icy_job=? AND icy_state='asked'", (job["job"],)):
            _icy_settle(c, "error", "Icypeas never answered for this person.")


def _apply_icy(c, email, note):
    """Use an email Icypeas found for this person (unless it already belongs to someone else you have)."""
    em = db.norm_email(email)
    keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
    owner = db.q1("SELECT pull_id, source FROM memory WHERE key=?", ("em:" + em,))
    other = db.q1("SELECT id FROM contacts WHERE id!=? AND LOWER(email)=? AND state='done' AND dup_email=0 LIMIT 1",
                  (c["id"], em))
    if other or (owner and "em:" + em not in keys and owner["source"] in ("seamless", "pull")):
        _icy_settle(c, "dup", "Icypeas's email already belongs to someone else you have, so it wasn't used.")
        return
    old = c["email"] if c["email"] and db.norm_email(c["email"]) != em else None
    msg = ((c["research_message"] + " · ") if c["research_message"] else "") + "Email found by Icypeas."
    db.x("""UPDATE contacts SET state='done', email=?, email_status='valid', email_source='icypeas', dup_email=0,
            email_2=COALESCE(?, email_2), icy_state='found', icy_note=?, research_message=?,
            resolved_at=COALESCE(resolved_at, ?) WHERE id=?""", (em, old, note, msg[:500], NOW(), c["id"]))
    memory.remember(keys + ["em:" + em], "pull", c["pull_id"], None, "email")
    memory.set_outcome(keys, "email")
    guess.learn(c["first_name"], c["last_name"], em, c["domain"], "icypeas")


def _icy_search_step(p, need):
    """Company lists: Seamless has run out. One page of Icypeas's people search for the companies that still have fewer
    people than you asked for (0.02 credits per person returned). Their emails are looked up next (_icy_tick)."""
    pid = p["id"]
    if p.get("mode") != "companies" or not cfg.ICYPEAS_SEARCH or p["stopping"] or need < 1:
        return False
    if not icypeas.ready()[0]:
        return False
    room = icypeas.room(pid)
    if room is not None and room < 1:
        return False
    key = f"icypeas_search:{pid}"
    st = db.get_meta(key) or {}
    if st.get("done"):
        return False
    cap = p["max_per_company"] or 0
    if "queue" not in st:
        short = [d for d in CO.ready_domains(pid) if not cap or _good_at(pid, d) < cap]
        st = {"queue": [short[i:i + 100] for i in range(0, len(short), 100)], "i": 0, "token": None, "pages": 0,
              "page_in_batch": 0}
    if st["i"] >= len(st["queue"]):
        st["done"] = True
        db.set_meta(key, st)
        return False
    batch = [d for d in st["queue"][st["i"]] if not cap or _good_at(pid, d) < cap]
    if not batch:
        st.update(i=st["i"] + 1, token=None, page_in_batch=0)
        db.set_meta(key, st)
        return True
    f = p["filters"]
    titles = list(((f.get("jobTitle") or {}).get("in")) or [])
    title_out = list(((f.get("jobTitle") or {}).get("out")) or [])
    countries = list(((f.get("contactCountry") or {}).get("in")) or [])
    leads, nxt, cost, stop = icypeas.find_people(batch, titles, title_out, countries, st.get("token"), pid)
    if stop == "later":
        db.set_meta(key, st)
        return True
    if stop:
        st.update(done=True, stopped=stop)
        db.set_meta(key, st)
        db.update_pull(pid, error=f"Icypeas search stopped: {stop}")
        return False
    _icy_take(p, leads, cap)
    st["pages"] = st.get("pages", 0) + 1
    st["page_in_batch"] = st.get("page_in_batch", 0) + 1
    if not nxt or st["page_in_batch"] >= max(1, cfg.ICYPEAS_SEARCH_MAX_PAGES):
        st.update(i=st["i"] + 1, token=None, page_in_batch=0)
    else:
        st["token"] = nxt
    db.set_meta(key, st)
    return True


def _icy_take(p, leads, cap):
    """People from a search page worth an email lookup: at one of your companies that is still short, in your
    countries, not excluded by your titles, not already pulled anywhere, not on do-not-pull. Most senior first, never
    more per company than you asked for."""
    pid = p["id"]
    f = p["filters"]
    rules = F.tool_excludes(f)
    wanted = list(((f.get("contactCountry") or {}).get("in")) or [])
    unwanted = list(((f.get("contactCountry") or {}).get("out")) or [])
    block = memory.Blocklist()
    page_keys = _pull_keys(pid)
    cands = []
    unreadable = 0
    for lead in leads:
        c = icypeas.read_lead(lead)
        if not c:
            unreadable += 1
            continue
        dom = CO.listed(pid, c["domain"])
        if not dom or not icypeas.country_ok(c["country"], wanted, unwanted):
            continue
        c.update(row_email="", seniority="", department="", listed=dom)
        if not c["company"]:
            c["company"] = db.q1("SELECT name FROM pull_companies WHERE pull_id=? AND domain=?", (pid, dom))["name"] or dom
        keys = db.person_keys(c["name"], c["company"], c["li_url"])
        if not keys or page_keys & set(keys) or memory.find(keys):
            continue
        if block.reason(c["name"], c["company"], c["domain"], c["li_url"], None) or _tool_exclude(c, rules):
            continue
        page_keys.update(keys)
        cands.append(c)
    if unreadable:
        db.update_pull(pid, error=f"{unreadable} people from Icypeas's search couldn't be read (see Accounts → last "
                                  f"answers); the others were used.")
    cands.sort(key=lambda c: guess.seniority_rank(c["seniority"], c["title"]))
    kept = 0
    now = NOW()
    for c in cands:
        if cap and _good_at(pid, c["listed"]) >= cap:
            continue
        db.x("""INSERT INTO contacts(pull_id,state,name,first_name,last_name,title,company,domain,li_url,country,
                icy_search,research_message,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)""",
             (pid, "pkept", c["name"], c["first_name"], c["last_name"], c["title"], c["company"], c["domain"],
              c["li_url"], c["country"], "Seamless didn't have this person; found by Icypeas's search.", now))
        kept += 1
    return kept


# ================================================================ 2.9: Prospeo (second source)
def _after_prospeo():
    """While Prospeo can be asked (or is only waiting out its rate limit), Icypeas only gets people Prospeo has already
    answered for: never both at once for one person."""
    return "AND COALESCE(prospeo_state,'') NOT IN ('','retry') " if prospeo.coming() else ""


# 2.9: never ask Prospeo about someone Icypeas is still looking up or already found (an answer on its way is paid for)
PRO_WAITING = "COALESCE(prospeo_state,'') IN ('','retry') AND COALESCE(icy_state,'') NOT IN ('asked','found')"


def _pro_tick(p, need, late=False):
    """One Prospeo email lookup (up to PROSPEO_BATCH people, answered at once) for people Seamless had no usable email
    for. Returns True while Prospeo still has work for this pull (so it isn't finished yet). A short wait (Prospeo's
    rate limit) keeps the pull waiting; a longer pause (errors) lets it finish, and prospeo_late() asks later."""
    pid = p["id"]
    if need < 1 or p["stopping"] or (p["status"] != "running" and not late):
        return False
    ok, _why = prospeo.ready()
    if not ok:
        r = prospeo.status()
        short = r["pause_reason"] and "slow down" in r["pause_reason"] and r["paused_until"] - NOW() <= 120
        return bool(short) and bool(db.q1(f"SELECT 1 x FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND "
                                          f"{PRO_WAITING} LIMIT 1", (pid,)))
    room = prospeo.room(pid)
    if room is not None and room < 1:
        for c in db.q(f"SELECT * FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND "
                      f"{PRO_WAITING}", (pid,)):
            _pro_settle(c, "skipped", f"Prospeo not asked: this pull reached PROSPEO_MAX_CREDITS_PER_PULL "
                                      f"({cfg.PROSPEO_MAX_CREDITS_PER_PULL}).")
        return False
    rows = db.q(f"SELECT * FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND {PRO_WAITING} "
                f"ORDER BY id LIMIT 300", (pid,))
    n = max(1, min(cfg.PROSPEO_BATCH, 50, int(room) if room is not None else 50,
                   need * 2 if p.get("mode") != "enrich" else 50))
    batch = _pro_screen(pid, rows, n, p)
    if batch:
        res, stop = prospeo.enrich(batch, pid)
        if stop == "later":
            return True
        for c in batch:
            r = res.get(c["id"])
            if not r:
                continue
            result, email, note = r
            if result == "found" and email:
                _apply_pro(c, email, note)
            elif result == "error":
                db.x("UPDATE contacts SET prospeo_state=?, prospeo_note=? WHERE id=?",
                     ("retry" if (c.get("prospeo_state") or "") == "" else "error", (note or "")[:300], c["id"]))
                if (c.get("prospeo_state") or "") == "retry":
                    _pro_settle(c, "error", note)
            else:
                _pro_settle(c, result, note)
        return prospeo.ready()[0]
    return bool(db.q1(f"SELECT 1 x FROM contacts WHERE pull_id=? AND {ICY_ELIGIBLE} AND "
                      f"{PRO_WAITING} LIMIT 1", (pid,)))


def prospeo_late():
    """2.9: people still waiting for Prospeo when a pull finished (Prospeo paused after errors, or out of credits and
    topped up) are asked later by themselves, for ICYPEAS_LATE_DAYS (3) days. Never for pulls you stopped."""
    if not cfg.ICYPEAS_LATE_DAYS or not prospeo.ready()[0]:
        return False
    since = NOW() - cfg.ICYPEAS_LATE_DAYS * 86400
    for r in db.q(f"""SELECT p.id FROM pulls p WHERE p.status='done' AND p.finished_at>=? AND
                     COALESCE(p.stop_reason,'') NOT LIKE 'Stopped by you%' AND EXISTS (SELECT 1 FROM contacts c WHERE
                     c.pull_id=p.id AND c.state IN ('pkept','no_email','failed','done') AND
                     COALESCE(c.prospeo_state,'') IN ('','retry') AND COALESCE(c.icy_state,'') NOT IN ('asked','found') AND (c.state!='done' OR c.email IS NULL OR c.email='' OR
                     LOWER(COALESCE(c.email_status,''))='invalid' OR c.dup_email=1)) ORDER BY p.finished_at LIMIT 5""",
                  (since,)):
        p = db.get_pull(r["id"])
        need = p["target"] - counts(p["id"])["emails"]
        if p.get("mode") == "enrich":
            need = max(need, 1)
        if _pro_tick(p, need, late=True):
            return True
    return False


def _pro_screen(pid, rows, n, p=None):
    """Free checks before asking Prospeo: enough details, not on do-not-pull, not asked in the last 90 days, and the
    company doesn't already have as many people with an email as you asked for."""
    block = memory.Blocklist()
    batch = []
    planned = collections.Counter()
    cap = (p or {}).get("max_per_company") or 0
    for c in rows:
        if len(batch) >= n:
            break
        if cap and c["state"] != "pkept" and (p or {}).get("mode") != "enrich":
            d = (CO.listed(pid, c["domain"]) if (p or {}).get("mode") == "companies" else None) or db.norm_domain(c["domain"])
            if d:
                have = db.q1(f"SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND (domain=? OR domain LIKE ?) AND "
                             f"(state IN ('kept','queued','pkept','unconfirmed','timed_out') OR ({DELIVERABLE}))",
                             (pid, d, "%." + d))["n"] + planned[d]
                if have >= cap:
                    _pro_settle(c, "skipped", "Not looked up in Prospeo: this company already has enough people.")
                    continue
                planned[d] += 1
        if not prospeo.lookup_input(c):
            _pro_settle(c, "skipped", "Not enough details for Prospeo (needs first + last name and company website, "
                                      "or a LinkedIn profile).")
            continue
        why = block.reason(c["name"], c["company"], c["domain"], c["li_url"], c["row_email"])
        if why:
            _pro_settle(c, "skipped", why)
            continue
        keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
        prev = prospeo.recently_asked(keys)
        if prev and prev["result"] == "found" and prev["email"]:
            _apply_pro(c, prev["email"], "Found by Prospeo earlier (no new charge).")
            continue
        if prev:
            _pro_settle(c, prev["result"], "Asked Prospeo about this person recently: " + (prev["note"] or ""))
            continue
        batch.append(c)
    return batch


def _pro_settle(c, result, note):
    """No Prospeo email for this person (a person found by Prospeo's search then has no email either)."""
    db.x("UPDATE contacts SET prospeo_state=?, prospeo_note=?, state=CASE WHEN state='pkept' AND prospeo_pid IS NOT NULL "
         "THEN 'no_email' ELSE state END, resolved_at=COALESCE(resolved_at, ?) WHERE id=?",
         (result, (note or "")[:300], NOW(), c["id"]))
    if c.get("state") == "pkept" and c.get("prospeo_pid"):
        db.x("UPDATE contacts SET research_message=? WHERE id=?", ("Found by Prospeo's search: " + (note or ""), c["id"]))
        memory.remember(db.person_keys(c["name"], c["company"], c["li_url"]), "pull", c["pull_id"], None, "no_email")


def _apply_pro(c, email, note):
    """Use an email Prospeo found for this person (unless it already belongs to someone else you have)."""
    em = db.norm_email(email)
    keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
    owner = db.q1("SELECT pull_id, source FROM memory WHERE key=?", ("em:" + em,))
    other = db.q1("SELECT id FROM contacts WHERE id!=? AND LOWER(email)=? AND state='done' AND dup_email=0 LIMIT 1",
                  (c["id"], em))
    if other or (owner and "em:" + em not in keys and owner["source"] in ("seamless", "pull")):
        _pro_settle(c, "dup", "Prospeo's email already belongs to someone else you have, so it wasn't used.")
        return
    old = c["email"] if c["email"] and db.norm_email(c["email"]) != em else None
    msg = ((c["research_message"] + " · ") if c["research_message"] else "") + "Email found by Prospeo."
    db.x("""UPDATE contacts SET state='done', email=?, email_status='valid', email_source='prospeo', dup_email=0,
            email_2=COALESCE(?, email_2), prospeo_state='found', prospeo_note=?, research_message=?,
            resolved_at=COALESCE(resolved_at, ?) WHERE id=?""", (em, old, note, msg[:500], NOW(), c["id"]))
    memory.remember(keys + ["em:" + em], "pull", c["pull_id"], None, "email")
    memory.set_outcome(keys, "email")
    guess.learn(c["first_name"], c["last_name"], em, c["domain"], "prospeo")


def _pro_search_step(p, need):
    """Company lists: Seamless has run out. One page of Prospeo's people search (25 people, 1 credit if it finds
    anyone) for the companies that still have fewer people than you asked for. Their emails are looked up next
    (_pro_tick). Off with the Accounts page switch."""
    pid = p["id"]
    if p.get("mode") != "companies" or p["stopping"] or need < 1:
        return False
    if not prospeo.search_ready()[0]:
        return False
    room = prospeo.room(pid)
    if room is not None and room < 1:
        return False
    key = f"prospeo_search:{pid}"
    st = db.get_meta(key) or {}
    if st.get("done"):
        return False
    cap = p["max_per_company"] or 0
    size = max(1, min(500, cfg.PROSPEO_SEARCH_COMPANIES))
    if "queue" not in st:
        short = [d for d in CO.ready_domains(pid) if not cap or _good_at(pid, d) < cap]
        st = {"queue": [short[i:i + size] for i in range(0, len(short), size)], "i": 0, "page": 1, "pages": 0}
    if st["i"] >= len(st["queue"]):
        st["done"] = True
        db.set_meta(key, st)
        return False
    batch = [d for d in st["queue"][st["i"]] if not cap or _good_at(pid, d) < cap]
    if not batch:
        st.update(i=st["i"] + 1, page=1)
        db.set_meta(key, st)
        return True
    f = p["filters"]
    titles = list(((f.get("jobTitle") or {}).get("in")) or [])
    title_out = list(((f.get("jobTitle") or {}).get("out")) or [])
    countries = list(((f.get("contactCountry") or {}).get("in")) or [])
    results, more, cost, stop = prospeo.find_people(batch, titles, title_out, countries, st.get("page", 1), pid)
    if stop == "later":
        db.set_meta(key, st)
        return True
    if stop:
        st.update(done=True, stopped=stop)
        db.set_meta(key, st)
        db.update_pull(pid, error=f"Prospeo search stopped: {stop}")
        return False
    _pro_take(p, results, cap)
    st["pages"] = st.get("pages", 0) + 1
    if not more or st.get("page", 1) >= max(1, cfg.PROSPEO_SEARCH_MAX_PAGES):
        st.update(i=st["i"] + 1, page=1)
    else:
        st["page"] = st.get("page", 1) + 1
    db.set_meta(key, st)
    return True


def _pro_take(p, results, cap):
    """People from a Prospeo search page worth an email lookup: at one of your companies that is still short, in your
    countries, not excluded by your titles, not already pulled anywhere, not on do-not-pull. Most senior first, never
    more per company than you asked for."""
    pid = p["id"]
    f = p["filters"]
    rules = F.tool_excludes(f)
    wanted = list(((f.get("contactCountry") or {}).get("in")) or [])
    unwanted = list(((f.get("contactCountry") or {}).get("out")) or [])
    block = memory.Blocklist()
    page_keys = _pull_keys(pid)
    cands = []
    for res in results:
        c = prospeo.read_result(res)
        if not c:
            continue
        dom = CO.listed(pid, c["domain"])
        if not dom or not icypeas.country_ok(c["country"], wanted, unwanted):
            continue
        if db.q1("SELECT 1 x FROM contacts WHERE prospeo_pid=? LIMIT 1", (c["prospeo_pid"],)):
            continue                                     # already found by an earlier search
        c.update(row_email="", seniority="", department="", listed=dom)
        if not c["company"]:
            c["company"] = db.q1("SELECT name FROM pull_companies WHERE pull_id=? AND domain=?", (pid, dom))["name"] or dom
        keys = db.person_keys(c["name"], c["company"], c["li_url"])
        if not keys or page_keys & set(keys) or memory.find(keys):
            continue
        if block.reason(c["name"], c["company"], c["domain"], c["li_url"], None) or _tool_exclude(c, rules):
            continue
        page_keys.update(keys)
        cands.append(c)
    cands.sort(key=lambda c: guess.seniority_rank(c["seniority"], c["title"]))
    kept = 0
    now = NOW()
    for c in cands:
        if cap and _good_at(pid, c["listed"]) >= cap:
            continue
        db.x("""INSERT INTO contacts(pull_id,state,name,first_name,last_name,title,company,domain,li_url,country,
                prospeo_pid,research_message,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
             (pid, "pkept", c["name"], c["first_name"], c["last_name"], c["title"], c["company"], c["domain"],
              c["li_url"], c["country"], c["prospeo_pid"], "Seamless didn't have this person; found by Prospeo's search.",
              now))
        kept += 1
    return kept


ENRICH_COLS = {
    "first_name": ("first_name", "firstname", "first", "given_name"),
    "last_name": ("last_name", "lastname", "last", "surname", "family_name"),
    "full_name": ("full_name", "fullname", "name", "contact_name", "person", "contact"),
    "company": ("company", "company_name", "organization", "organisation", "account_name", "employer",
                "account"),
    "website": ("website", "domain", "company_domain", "company_website", "website_url", "company_url", "url",
                "homepage"),
    "linkedin": ("linkedin", "linkedin_url", "linkedin_profile", "li_url", "profile_url", "person_linkedin_url",
                 "linkedin_profile_url"),
    "title": ("title", "job_title", "position", "role", "jobtitle"),
    "email": ("email", "work_email", "old_email", "email_address", "contact_email"),
}


def enrich_columns(header):
    """Which of your columns hold the name, company, website, LinkedIn, job title and old email."""
    norm = [re.sub(r"[^a-z0-9]+", "_", (h or "").strip().lower()).strip("_") for h in header]
    out = {}
    for field, names in ENRICH_COLS.items():
        for n in names:
            if n in norm and norm.index(n) not in out.values():
                out[field] = norm.index(n)
                break
    return out


FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com", "outlook.com", "live.com",
             "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "gmx.com", "gmx.de", "web.de", "proton.me",
             "protonmail.com", "yandex.com", "mail.com", "zoho.com", "rediffmail.com", "comcast.net", "att.net",
             "verizon.net", "sbcglobal.net", "hotmail.co.uk", "yahoo.co.uk", "live.co.uk", "outlook.co.il",
             "walla.co.il", "bezeqint.net", "t-online.de", "orange.fr", "free.fr", "laposte.net", "libero.it"}


def enrich_parse(header, rows, mapping):
    """Your rows -> people to look up. Free: nothing is spent here."""
    from .companies import _domain
    get = lambda r, f: (r[mapping[f]].strip() if f in mapping and mapping[f] is not None and mapping[f] < len(r)
                        else "")
    people = []
    for idx, r in enumerate(rows):
        first, last, full = get(r, "first_name"), get(r, "last_name"), get(r, "full_name")
        if not (first and last) and full and len(full.split()) >= 2:
            parts = full.split()
            first, last = first or parts[0], last or parts[-1]
        name = f"{first} {last}".strip() if first or last else full
        old = db.norm_email(get(r, "email"))
        site = _domain(get(r, "website"))
        if not site and old and old.split("@")[1] not in FREE_MAIL:
            site = _domain(old.split("@")[1])
        li = get(r, "linkedin")
        li = li if db.norm_li(li) else ""
        people.append({"idx": idx, "input": list(r), "first_name": first, "last_name": last,
                       "name": name, "company": get(r, "company"), "domain": site, "li_url": li,
                       "title": get(r, "title"), "old_email": old})
    return people


def enrich_check(header, rows, mapping=None):
    """Before anything is spent: how many rows can be looked up, how many you already have, the most it can cost."""
    mapping = mapping if mapping is not None else enrich_columns(header)
    people = enrich_parse(header, rows, mapping)
    block = memory.Blocklist()
    st = collections.Counter()
    seen = set()
    known = _known_index()
    for c in people:
        kind = _enrich_kind(c, block, seen, known)[0]
        st[kind] += 1
    return {"columns": {k: (header[v] if v is not None and v < len(header) else None) for k, v in mapping.items()},
            "mapping": mapping, "rows": len(people), "counts": dict(st),
            "seamless_max": st["lookup"], "seamless_on": cfg.ENRICH_USE_SEAMLESS,
            "icypeas_ready": icypeas.ready()[0], "icypeas_why": icypeas.ready()[1],
            "prospeo_ready": prospeo.ready()[0], "prospeo_why": prospeo.ready()[1],
            "guessing_ready": verifier.ready()[0],
            "default_max_credits": math.ceil(st["lookup"] * cfg.ENRICH_DEFAULT_MAX_CREDITS) if st["lookup"] else 0,
            "sample": [{k: c[k] for k in ("name", "company", "domain", "li_url", "title")} for c in people[:5]]}


def _enrich_kind(c, block, seen, known):
    """('lookup'|'have'|'looked_before'|'thin'|'dnp'|'dup', detail)."""
    keys = db.person_keys(c["name"], c["company"], c["li_url"])
    if keys and seen & set(keys):
        return "dup", None
    seen.update(keys)
    has_name = bool(c["first_name"] and c["last_name"])
    if not (db.norm_li(c["li_url"]) or (has_name and (c["company"] or c["domain"]))):
        return "thin", None
    why = block.reason(c["name"], c["company"], c["domain"], c["li_url"], None)
    if why:
        return "dnp", why
    have = next((known[k] for k in keys if k in known), None)
    if have:
        return "have", have
    hit = memory.find(keys)
    if hit:
        for a in accounts.all_accounts():              # researched in Seamless before: its saved contact is free
            rec = memory.saved_match(a["id"], c["name"], c["company"], c["li_url"])
            email = pick_email(rec)[0] if rec else None
            if email and db.norm_email(email):
                return "have", {"email": db.norm_email(email)}
        return "looked_before", hit
    return "lookup", None


def _known_index():
    """Every person you already have a usable email for, by memory key (built once per file)."""
    idx = {}
    for r in db.q(f"SELECT * FROM contacts WHERE {DELIVERABLE} ORDER BY id DESC"):
        for k in db.person_keys(r["name"], r["company"], r["li_url"], r["row_email"]):
            if not k.startswith("em:"):
                idx.setdefault(k, r)
    return idx


def create_enrich(name, header, rows, mapping=None, max_credits=None, account_choice="auto"):
    """A pull of mode 'enrich': your rows are the people; nothing is searched."""
    if not rows:
        raise PullError("That file has no rows.")
    if len(rows) > cfg.ENRICH_MAX_ROWS:
        raise PullError(f"That file has {len(rows):,} rows; the most is {cfg.ENRICH_MAX_ROWS:,} (ENRICH_MAX_ROWS).")
    mapping = mapping if mapping is not None else enrich_columns(header)
    if not any(f in mapping for f in ("linkedin", "full_name", "last_name")):
        raise PullError("Couldn't find a name or LinkedIn column. Tell Lead Puller which column is which.")
    order = accounts.ordered_for(account_choice or "auto")
    if cfg.ENRICH_USE_SEAMLESS and not order:
        raise PullError("No Seamless account is switched on. Add your API key on the Accounts page.")
    people = enrich_parse(header, rows, mapping)
    block = memory.Blocklist()
    seen = set()
    known = _known_index()
    kinds = [(c, *_enrich_kind(c, block, seen, known)) for c in people]
    lookups = sum(1 for _, k, _ in kinds if k == "lookup")
    if max_credits in (None, "", 0, "0"):
        max_credits = max(1, math.ceil(lookups * cfg.ENRICH_DEFAULT_MAX_CREDITS))
    max_credits = int(max_credits)
    if max_credits < 1:
        raise PullError("Max credits must be at least 1.")
    usable = sum(1 for _, k, _ in kinds if k not in ("thin", "dnp", "dup"))
    now = NOW()
    aid = order[0]["id"] if order else None
    pid = db.x("""INSERT INTO pulls(name,prompt,filters_json,target,max_credits,max_per_company,account_choice,status,
                  created_at,updated_at,mode,enrich_header) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
               ((name or f"Enrich {len(rows):,} contacts")[:90], "", "{}", max(1, usable), max_credits, 0,
                str(account_choice or "auto"), "queued", now, now, "enrich", json.dumps(header)))
    with db.tx() as con:
        for c, kind, detail in kinds:
            state, reason, skind, msg, email, src, ffree = "kept", None, None, None, None, None, 0
            if kind == "thin":
                state, reason, skind = "skipped", "Not enough to look up (needs LinkedIn, or full name + company)", "thin"
            elif kind == "dnp":
                state, reason, skind = "skipped", detail, "dnp"
            elif kind == "dup":
                state, reason, skind = "skipped", "Same person twice in your file", "filedup"
            elif kind == "have":
                state, msg, email, src, ffree = "done", "You already had this email (no credits).", detail["email"], \
                    "already", 1
            elif kind == "looked_before":
                state, msg = "no_email", "Already looked up in Seamless before, so not paid for again."
            con.execute(
                """INSERT INTO contacts(pull_id,account_id,state,skip_reason,skip_kind,name,first_name,last_name,title,
                   company,domain,li_url,research_message,email,email_status,email_source,filled_free,resolved_at,
                   enrich_idx,enrich_input,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, aid, state, reason, skind, c["name"], c["first_name"], c["last_name"], c["title"], c["company"],
                 c["domain"], c["li_url"], msg, email, "valid" if email else None, src, ffree,
                 now if state in ("done", "no_email") else None, c["idx"], json.dumps(c["input"]), now))
    return pid


def enrich_rows(pid):
    """Your file back, in its order, with the results added. Rows for the same person twice share the answer."""
    p = db.get_pull(pid)
    header = json.loads(p.get("enrich_header") or "[]")
    rows = db.q("SELECT * FROM contacts WHERE pull_id=? ORDER BY enrich_idx, id", (pid,))
    by_key = {}
    for c in rows:
        if c["skip_kind"] != "filedup":
            for k in db.person_keys(c["name"], c["company"], c["li_url"]):
                by_key.setdefault(k, c)
    out = []
    for c in rows:
        src = c
        if c["skip_kind"] == "filedup":
            src = next((by_key[k] for k in db.person_keys(c["name"], c["company"], c["li_url"]) if k in by_key), c)
        usable = src["state"] == "done" and src["email"] and (src["email_status"] or "").lower() != "invalid" \
            and not src["dup_email"]
        note = src["skip_reason"] if src["state"] == "skipped" else (src["research_message"] or src["icy_note"] or "")
        if src["state"] in ("no_email", "failed") and src["icy_note"] and src["icy_state"] not in ("found",):
            note = ((src["research_message"] or "") + " · Icypeas: " + src["icy_note"]).strip(" ·")
        out.append({"input": json.loads(c["enrich_input"] or "[]"), "email": src["email"] if usable else "",
                    "email_status": "valid" if usable and src["email_source"] in ("icypeas", "prospeo", "guessed", "already")
                    else (src["email_status"] or "" if usable else ""),
                    "source": SOURCE_LABEL.get(src["email_source"] or "", "") if usable else "",
                    "title": src["title"] or "", "linkedin": src["li_url"] or "", "company": src["company"] or "",
                    "website": src["domain"] or "", "note": note or ("" if usable else "No email found.")})
    return header, out


SOURCE_LABEL = {"seamless": "seamless", "icypeas": "icypeas (verified)", "prospeo": "prospeo (verified)",
                "guessed": "guessed (MillionVerifier: valid)",
                "already": "already had"}


# ================================================================ answers
STATUS_RANK = {"valid": 3, "verified": 3, "deliverable": 3, "risky": 2, "catch-all": 2, "catchall": 2,
               "accept-all": 2, "unknown": 1, "": 1, "invalid": 0, "undeliverable": 0}


def _pct(v):
    try:
        return float(str(v).strip().rstrip("%"))
    except (TypeError, ValueError):
        return -1.0


def pick_email(rec):
    """One email per person. best: best status, then highest confidence, then Seamless's primary."""
    primary = (rec.get("email") or "").strip()
    cands = []
    for i in (1, 2, 3):
        e = (rec.get(f"email{i}") or "").strip()
        if e and "@" in e and e.lower() not in [c[0].lower() for c in cands]:
            cands.append((e, rec.get(f"email{i}EmailAI") or rec.get(f"email{i}Status"), rec.get(f"email{i}TotalAI")))
    if primary and "@" in primary and primary.lower() not in [c[0].lower() for c in cands]:
        cands.insert(0, (primary, rec.get("emailStatus"), None))
    if not cands:
        return None, None, None, []
    is_primary = lambda c: bool(primary) and c[0].lower() == primary.lower()
    if cfg.EMAIL_PICK == "seamless" and primary:
        best = next(c for c in cands if is_primary(c))
    else:
        best = max(cands, key=lambda c: (STATUS_RANK.get((c[1] or "").strip().lower(), 1), _pct(c[2]), is_primary(c)))
    others = [c[0] for c in cands if c[0].lower() != best[0].lower()]
    return best[0], best[1], best[2], others


def _same_person(c, rec):
    """Does this answer belong to this contact? (Used only when the answer has no searchResultId.)"""
    li_a, li_b = db.norm_li(c["li_url"]), db.norm_li(rec.get("lIProfileUrl") or rec.get("liUrl") or "")
    if li_a and li_b:
        return li_a == li_b
    na = db.norm(c["name"])
    nb = db.norm(rec.get("fullName") or f"{rec.get('firstName') or ''} {rec.get('lastName') or ''}")
    if not na or na != nb:
        return False
    # Same name is not enough (two Anna Duboises at two companies): the company must match too.
    dom_a, dom_b = db.norm_domain(c["domain"]), db.norm_domain(rec.get("companyDomain") or "")
    if dom_a and dom_b:
        return dom_a == dom_b
    co_a, co_b = db.norm_company(c["company"]), db.norm_company(rec.get("companyName") or rec.get("company") or "")
    return bool(co_a) and co_a == co_b


def _apply_contact(c, rec, status, message, free=False):
    email, estatus, conf, others = pick_email(rec)
    techs = rec.get("companyTechnologies") or rec.get("topTechnologies") or rec.get("technologies") or ""
    if isinstance(techs, list):
        techs = ", ".join(str(t) for t in techs)
    em = db.norm_email(email)
    dup = 0
    if em:
        owner = db.q1("SELECT pull_id, source FROM memory WHERE key=?", ("em:" + em,))
        mine = set(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]))
        if owner and "em:" + em not in mine:
            # The same email was already pulled for someone else (e.g. a shared info@ address).
            other = db.q1("SELECT id FROM contacts WHERE id!=? AND LOWER(email)=? AND state='done' LIMIT 1", (c["id"], em))
            if other or owner["source"] in ("seamless", "pull"):
                dup = 1
    fields = {"state": "done" if email else "no_email", "research_status": status, "research_message": message,
              "resolved_at": NOW(), "email": email, "email_status": estatus, "email_confidence": conf,
              "email_2": others[0] if others else None, "email_3": others[1] if len(others) > 1 else None,
              "phone": rec.get("contactPhone1"), "phone_type": rec.get("contactPhone1DataType"),
              "company_phone": rec.get("companyPhone1"), "technologies": techs or None,
              "contact_json": json.dumps(rec), "filled_free": 1 if free else 0, "dup_email": dup,
              "email_source": "seamless" if email else None}
    for col, keys in (("first_name", ("firstName",)), ("last_name", ("lastName",)), ("title", ("jobTitle",)),
                      ("city", ("city",)), ("region", ("state",))):
        for k in keys:
            if rec.get(k):
                fields[col] = rec[k]
    if rec.get("companyDomain") and not c["domain"]:
        fields["domain"] = db.norm_domain(rec["companyDomain"])
    cols = ", ".join(f"{k}=?" for k in fields)
    db.x(f"UPDATE contacts SET {cols} WHERE id=?", (*fields.values(), c["id"]))
    keys = db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"])
    memory.set_outcome(keys, "email" if email else "no_email")
    if em and not dup:
        memory.remember(["em:" + em], "pull", c["pull_id"], c["account_id"], "email")
        guess.learn(fields.get("first_name") or c["first_name"], fields.get("last_name") or c["last_name"], em,
                    fields.get("domain") or c["domain"], "pull")
    for t in [t.strip() for t in (techs or "").split(",") if t.strip()][:40]:
        db.x("INSERT INTO techs(name,seen) VALUES(?,1) ON CONFLICT(name) DO UPDATE SET seen=seen+1", (t[:80],))


def _apply_result(row, account_id):
    rid = row.get("requestId")
    req = db.q1("SELECT * FROM research_requests WHERE request_id=? AND account_id=?", (rid, account_id)) if rid else None
    if not req:
        return
    status = (row.get("status") or "").lower()
    if status not in seamless.TERMINAL:
        return
    if req["resolved_at"] and not req["gave_up"]:
        return                                      # already handled (Seamless sometimes repeats a row)
    rec = row.get("contact") or {}
    sid = row.get("searchResultId")
    c = None
    if sid:
        c = db.q1("SELECT * FROM contacts WHERE account_id=? AND sid=? AND submitted_at IS NOT NULL", (account_id, sid))
    elif req["contact_id"] and rec:
        # No searchResultId in the answer: matched by the order Seamless gave the request IDs, trusted only if the
        # answer is visibly the same person. Otherwise it stays unmatched (never given to the wrong person) and
        # is looked up free in your Seamless saved contacts when the pull finishes.
        cand = db.q1("SELECT * FROM contacts WHERE id=?", (req["contact_id"],))
        c = cand if cand and _same_person(cand, rec) else None
    looked_up = None
    if not c and req["contact_id"]:
        cand = db.q1("SELECT * FROM contacts WHERE id=?", (req["contact_id"],))
        if cand and not cand["sid"]:
            looked_up = cand                     # 2.3: a person from your file, looked up by LinkedIn / name + company
    late = bool(req["gave_up"])
    now = NOW()
    first_time = not req["status"]
    db.x("UPDATE research_requests SET status=?, resolved_at=COALESCE(resolved_at, ?), gave_up=0 WHERE request_id=?",
         (status, now, rid))
    if first_time and status in seamless.NOT_CHARGED:
        db.log_credits(req["pull_id"], account_id, "research", -1, None,
                       "already researched before in Seamless: not charged" if status != "error" else
                       "Seamless error on one person: not charged")
    if not c and looked_up and looked_up["state"] in ("queued", "timed_out"):
        msg = ("Seamless answered with a different person, so it wasn't used." if status == "done" and rec else
               (row.get("message") or f"Seamless: {status}"))
        db.x("UPDATE contacts SET state='no_email', research_status=?, research_message=?, resolved_at=? WHERE id=?",
             (status, msg, now, looked_up["id"]))
        memory.set_outcome(db.person_keys(looked_up["name"], looked_up["company"], looked_up["li_url"],
                                          looked_up["row_email"]), "no_email")
        return
    if not c:
        return
    if c["state"] not in ("queued", "timed_out"):
        return
    if status == "done" and rec:
        _apply_contact(c, rec, status, "Arrived late; filled in (no extra charge)." if late else "")
        return
    if status in ("duplicate", "contact-already-researched"):
        saved = memory.saved_match(account_id, c["name"], c["company"], c["li_url"])
        if not saved:
            acct = accounts.get(account_id)
            try:
                memory.sync_saved(acct, force=True)
            except seamless.SeamlessError:
                pass
            saved = memory.saved_match(account_id, c["name"], c["company"], c["li_url"])
        if saved:
            _apply_contact(c, saved, status, "Already researched in Seamless: filled in free from your saved contacts.",
                           free=True)
            return
        db.x("UPDATE contacts SET state='no_email', research_status=?, research_message=?, resolved_at=? WHERE id=?",
             (status, "Already researched in Seamless before; not charged.", now, c["id"]))
        memory.set_outcome(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]), "no_email")
        return
    db.x("UPDATE contacts SET state=?, research_status=?, research_message=?, resolved_at=? WHERE id=?",
         ("no_email" if status in ("not found", "missing", "done") else "failed", status,
          row.get("message") or "", now, c["id"]))
    memory.set_outcome(db.person_keys(c["name"], c["company"], c["li_url"], c["row_email"]), "no_email")


def _poll(p, force=False):
    now = NOW()
    if not force and now - (p.get("last_poll") or 0) < cfg.POLL_SECONDS:
        return
    db.update_pull(p["id"], last_poll=now)
    pending = db.q("SELECT request_id, account_id FROM research_requests WHERE pull_id=? AND resolved_at IS NULL "
                   "ORDER BY created_at LIMIT 500", (p["id"],))
    by = {}
    for r in pending:
        by.setdefault(r["account_id"], []).append(r["request_id"])
    for aid, rids in by.items():
        acct = accounts.get(aid)
        if not acct or not acct["api_key"]:
            continue
        for i in range(0, len(rids), 100):
            for row in seamless.poll_research(rids[i:i + 100], acct):
                _apply_result(row, aid)


def _give_up(pid, message):
    now = NOW()
    for req in db.q("SELECT * FROM research_requests WHERE pull_id=? AND resolved_at IS NULL", (pid,)):
        db.x("UPDATE research_requests SET resolved_at=?, gave_up=1, late_polled_at=? WHERE request_id=?",
             (now, now, req["request_id"]))
    db.x("UPDATE contacts SET state='timed_out', research_message=? WHERE pull_id=? AND state='queued'", (message, pid))


def icypeas_late():
    """2.5: Icypeas answers that arrive after a pull finished are still filled in, and people still waiting for
    Icypeas (a pause, a rate limit) are asked later by themselves, for ICYPEAS_LATE_DAYS. Never for pulls you stopped."""
    if not cfg.ICYPEAS_LATE_DAYS or not icypeas.key():
        return False
    since = NOW() - cfg.ICYPEAS_LATE_DAYS * 86400
    for r in db.q("""SELECT p.id FROM pulls p WHERE p.status='done' AND p.finished_at>=? AND
                     COALESCE(p.stop_reason,'') NOT LIKE 'Stopped by you%' AND (EXISTS (SELECT 1 FROM icypeas_jobs j
                     WHERE j.pull_id=p.id AND j.done_at IS NULL) OR EXISTS (SELECT 1 FROM contacts c WHERE
                     c.pull_id=p.id AND c.state IN ('pkept','no_email','failed','done') AND
                     COALESCE(c.icy_state,'') IN ('','retry') AND (c.state!='done' OR c.email IS NULL OR c.email='' OR
                     LOWER(COALESCE(c.email_status,''))='invalid' OR c.dup_email=1))) ORDER BY p.finished_at LIMIT 5""",
                  (since,)):
        p = db.get_pull(r["id"])
        need = p["target"] - counts(p["id"])["emails"]
        if p.get("mode") == "enrich":
            need = max(need, 1)
        if _icy_tick(p, need, late=True):
            return True
    return False


def poll_late():
    """Answers that arrive after the tool stopped waiting are still filled in (free) for LATE_ANSWER_HOURS."""
    now = NOW()
    due = db.q("""SELECT request_id, account_id FROM research_requests WHERE gave_up=1 AND created_at>? AND
                  (late_polled_at IS NULL OR late_polled_at<?) LIMIT 500""",
               (now - cfg.LATE_ANSWER_HOURS * 3600, now - cfg.LATE_POLL_MINUTES * 60))
    if not due:
        return
    by = {}
    for r in due:
        by.setdefault(r["account_id"], []).append(r["request_id"])
    for aid, rids in by.items():
        acct = accounts.get(aid)
        db.x(f"UPDATE research_requests SET late_polled_at=? WHERE request_id IN ({','.join('?' * len(rids))})",
             (now, *rids))
        if not acct:
            continue
        try:
            for i in range(0, len(rids), 100):
                for row in seamless.poll_research(rids[i:i + 100], acct):
                    _apply_result(row, aid)
        except seamless.SeamlessError:
            pass


# ================================================================ free and cheap helpers
def check_count(filters, account_choice="auto"):
    """How many people Seamless has for these filters. Costs 1 credit (one result is returned)."""
    f = F.clean(filters)
    if not F.meaningful(f):
        raise PullError("Pick at least one search filter first.")
    acct = next((a for a in accounts.ordered_for(account_choice) if (accounts.usable(a) or 1) >= 1), None)
    if not acct:
        raise PullError("No Seamless account with credits to spare.")
    rows, sup, credits = seamless.search_contacts(F.search_body(f), 1, None, acct, None, note="check how many match")
    return {"total": sup.get("total"), "credits": credits, "account": acct["name"]}


def estimate(target):
    """Credits for N emails, from your own finished pulls (1.2 per email until there are 50+ emails of history)."""
    c = db.q1("SELECT COALESCE(SUM(credits),0) c FROM ledger WHERE pull_id IN (SELECT id FROM pulls WHERE status='done')")["c"]
    e = db.q1(f"SELECT COUNT(*) n FROM contacts WHERE pull_id IN (SELECT id FROM pulls WHERE status='done') "
              f"AND {DELIVERABLE}")["n"]
    per = (c / e) if e >= 50 and c else 1.2
    return {"per_email": round(per, 2), "credits": math.ceil(int(target or 0) * per), "based_on": e if e >= 50 else 0}


# ================================================================ worker thread
class Worker(threading.Thread):
    def __init__(self, interval=0.5):
        super().__init__(daemon=True)
        self.interval = interval
        self._halt = threading.Event()

    def run(self):
        while not self._halt.is_set():
            try:
                busy = tick()
            except Exception:              # noqa: BLE001 - the loop must survive anything
                import logging
                logging.exception("worker tick failed")
                busy = False
            self._halt.wait(self.interval if busy else 2.0)

    def stop(self):
        self._halt.set()
