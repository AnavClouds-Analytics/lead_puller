"""A deliberately awkward fake Seamless.AI v1 API, for money and data-safety tests.

It charges exactly as Seamless's docs describe (search: 1 credit per 50 rows returned; research: 1 for the email
and 5 for the phone per person sent, the phone only if asked for or if the user's Contact Data is Full Contact, people already researched in that Seamless organization are 'duplicate' and free) and keeps its own books
per API key, so tests can compare what the tool thinks it spent with what was really charged.
It misbehaves on purpose: shuffled / partial / duplicated poll answers, rows without searchResultId, 429s,
500s, timeouts after charging, expired paging tokens, short pages when credits run low, another account's
search IDs rejected.
"""
import base64
import json
import random
import re

import httpx

SIZES = ["0 - 1 (Self-employed)", "2 - 10", "11 - 50", "51 - 200", "201 - 500", "501 - 1,000",
         "1,001 - 5,000", "5,001 - 10,000", "10,001+"]
COUNTRIES = ["United States"] * 6 + ["Canada"] * 2 + ["Israel", "Germany"]
TITLES = ["Chief Technology Officer", "VP Engineering", "Head of IT", "CTO", "Engineering Intern",
          "Director of Engineering", "IT Recruiter"]
FIRST = ["John", "Priya", "José", "Anna", "Mark", "Wei", "Sara", "Omar", "Liam", "Noa", "Chloé", "Dan", "Ava", "Raj"]
LAST = ["Smith", "Müller", "O'Brien", "Cohen", "Garcia", "Chen", "Patel", "Levi", "Brown", "Dubois", "Rossi", "Kim"]
TECHS = [["Salesforce", "Slack"], ["HubSpot"], ["Salesforce", "Tableau"], ["Zoho CRM"], [], ["AWS", "Salesforce"]]


# Every fake company uses one real-world email format; some accept every address (catch-all), some mix two formats.
FORMATS = ["first.last", "first", "flast", "firstlast", "first_last", "f.last"]


def company_format(co, i):
    if co % 13 == 4:
        return "first.last" if i % 2 else "flast"          # two formats in use at one company
    return FORMATS[co % len(FORMATS)]


def is_catch_all(domain):
    m = re.match(r"acme(\d+)\.com$", domain or "")
    return bool(m) and int(m.group(1)) % 7 == 3


def local_for(fmt, first, last):
    f, l = slug(first), slug(last)
    return {"first.last": f"{f}.{l}", "first": f, "flast": f"{f[0]}{l}", "firstlast": f"{f}{l}",
            "first_last": f"{f}_{l}", "f.last": f"{f[0]}.{l}"}[fmt]


def make_people(n=900, seed=7):
    rnd = random.Random(seed)
    people = []
    names_at = set()
    taken = set()
    for i in range(n):
        co = rnd.randint(0, 260)
        company = f"Staffing Partners {co}" if co % 17 == 0 else f"Acme Software {co}"
        domain = f"acme{co}.com"
        if co == 5:
            company, domain = "Acme Software 6", "acme6-labs.io"     # same name as co 6, another firm
        if co % 29 == 9:
            domain = ""                                               # no website on record
        size = "" if co % 41 == 3 else SIZES[co % len(SIZES)]          # some companies have no size on record
        first, last = FIRST[i % len(FIRST)], LAST[(i * 7) % len(LAST)]
        j = 1
        while (first, last, co) in names_at:                      # no namesakes at one company (a test adds some)
            last = LAST[(i * 7 + j) % len(LAST)]
            j += 1
            if j > len(LAST):
                first = FIRST[(i + j) % len(FIRST)]
        names_at.add((first, last, co))
        li = f"https://www.linkedin.com/in/{first.lower()}-{i}/"
        if i % 9 == 0:
            li = ""
        elif i % 4 == 0:
            li = f"http://linkedin.com/in/{first.lower()}-{i}?trk=x"
        people.append({"pid": i, "first": first, "last": last, "name": f"{first} {last}", "company": company,
                       "domain": domain, "title": TITLES[i % len(TITLES)], "seniority": "C-Level" if i % 3 == 0 else "VP",
                       "department": "Engineering", "country": COUNTRIES[i % len(COUNTRIES)], "liUrl": li,
                       "industries": ["Computer Software"] if co % 5 else ["Staffing & Recruiting"], "size": size,
                       "techs": TECHS[co % len(TECHS)],
                       "lastModifiedAt": "2023-01-15 10:00:00" if i % 6 == 0 else "2026-08-01 10:00:00"})
        people[-1]["email"] = mailbox_for(people[-1], co, i, taken)
    return people


def mailbox_for(p, co, i, taken):
    """The person's real work mailbox, in their company's format (made unique if two people collide)."""
    if not p["domain"]:
        return f"{slug(p['first'])}.{slug(p['last'])}.p{p['pid']}@nodomain.example"
    local = local_for(company_format(co, i), p["first"], p["last"])
    e, k = f"{local}@{p['domain']}", 2
    while e in taken:
        e, k = f"{local}{k}@{p['domain']}", k + 1
    taken.add(e)
    return e


def slug(s):
    return re.sub(r"[^a-z]", "", s.lower().replace("é", "e").replace("ü", "u"))


def email_for(p):
    """The person's real mailbox: the fake knows whose it is, so a test can prove every email went to the right person."""
    return p["email"]


class FakeSeamless:
    def __init__(self, people=None, balance=100_000, seed=1):
        self.people = people if people is not None else make_people()
        self.by_pid = {p["pid"]: p for p in self.people}
        self.mailboxes = {p["email"]: p["pid"] for p in self.people}
        self.rnd = random.Random(seed)
        self.pools = {"key-alpha-1111": balance}
        self.shared_pool = False          # True: every key draws on (and de-duplicates in) one organization
        self.cur = None
        self.charged_by_key = {}
        self.charges = []
        self.calls = []                   # (key, method, path)
        self.searches = []                # (key, body)
        self.sid_to_pid = {}
        self.sid_key = {}
        self.search_n = 0
        self.requests = {}
        self.rid_key = {}
        self.researched = {}              # org -> {pid: times charged}
        self.saved = {}                   # org -> {pid: record}
        self.foreign_sid_rejected = 0
        self.clock = lambda: 0.0
        # misbehaviour switches
        self.chaos_poll = False
        self.flaky_rate = 0.0
        self.research_fail_next = None    # 500_after_charge | timeout_after_charge | 500_before_charge
        self.token_ttl = None
        self.shuffle_request_ids = False
        self.slow_pids = set()
        self.row_email_for_researched = True   # search rows show the email of people your org already researched
        self.email_override = {}
        self.drop_sid = False                  # every poll answer without searchResultId
        self.leak_domains = False
        self.clue_lookups = 0
        # 2.8.3: what each key's Seamless user is set to, and how Seamless treats researchTypes
        self.contact_data = {}                 # key -> "full" (default: email + phone, 6 credits) | "email"
        self.ignore_research_types = set()     # keys where Seamless charges Full Contact whatever it's asked
        self.refuse_email_only = {}            # key -> Seamless's error code (403) for an email-only request
        self.research_bodies = []              # (key, body) of every research request
        self.extra_spend = {}                  # key -> credits to take on the next research (someone else using it)

    # ------------------------------------------------------------------ accounts / books
    def add_key(self, key, balance):
        self.pools[key] = balance

    def org(self, key=None):
        return "shared" if self.shared_pool else (key or self.cur)

    def pool_key(self, key=None):
        return next(iter(self.pools)) if self.shared_pool else (key or self.cur)

    def balance_of(self, key):
        return self.pools[self.pool_key(key)]

    @property
    def charged(self):
        return sum(self.charged_by_key.values())

    def charge(self, kind, n):
        self.pools[self.pool_key()] -= n
        if kind == "outside":                   # spent by someone else on the same Seamless user, not this tool
            return
        self.charged_by_key[self.cur] = self.charged_by_key.get(self.cur, 0) + n
        self.charges.append((self.cur, kind, n))

    def researched_in(self, org):
        return self.researched.setdefault(org, {})

    def _resp(self, status, body, extra=None):
        headers = {"X-PublicAPI-Credits": str(self.balance_of(self.cur)), "X-RateLimit-Reset": str(self.clock() + 1)}
        headers.update(extra or {})
        return httpx.Response(status, json=body, headers=headers)

    # ------------------------------------------------------------------ records
    def record(self, p):
        i = p["pid"]
        has = not (p["country"] in ("Germany", "Israel") and i % 4 == 0)
        email = (self.email_override[i] or None) if i in self.email_override else (email_for(p) if has else None)
        status = "invalid" if i % 23 == 0 else ("risky" if i % 5 == 0 else "valid")
        return {"firstName": p["first"], "lastName": p["last"], "fullName": p["name"], "email": email,
                "email1": email, "email1EmailAI": status, "email1TotalAI": "95%",
                "contactPhone1": f"415.555.{i:04d}", "contactPhone1DataType": "mobile", "companyName": p["company"],
                "jobTitle": p["title"], "lIProfileUrl": p["liUrl"], "companyDomain": p["domain"],
                "country": p["country"], "companyTechnologies": ", ".join(p["techs"])}

    def row(self, p, sid):
        r = {"searchResultId": sid, "name": p["name"], "company": p["company"], "domain": p["domain"],
             "title": p["title"], "seniority": p["seniority"], "department": p["department"], "country": p["country"],
             "state": "", "city": "Springfield", "liUrl": p["liUrl"], "industries": p["industries"],
             "employeeSizeRange": p["size"], "lastModifiedAt": p["lastModifiedAt"]}
        if self.row_email_for_researched and p["pid"] in self.saved.get(self.org(), {}):
            r["email"] = self.saved[self.org()][p["pid"]]["email"]
        return r

    # ------------------------------------------------------------------ router
    def handler(self, request: httpx.Request):
        path = request.url.path.split("/api/client/v1")[-1]
        key = request.headers.get("Token")
        self.calls.append((key, request.method, path))
        if key not in self.pools:
            self.cur = next(iter(self.pools))
            return httpx.Response(401, json={"message": "Unauthorized"})
        self.cur = key
        if path in ("/search/contacts", "/contacts/research/poll", "/search/locations") and self.flaky_rate:
            r = self.rnd.random()
            if r < self.flaky_rate / 2:
                return self._resp(500, {"message": "boom"})
            if r < self.flaky_rate:
                return self._resp(429, {"message": "slow down"}, {"X-RateLimit-Reset": str(self.clock() + 2)})
        if path == "/search/locations":
            q = request.url.params.get("q", "").lower()
            known = ["United States", "Canada", "Israel", "Germany", "Toronto, Ontario, Canada"]
            return self._resp(200, {"data": [{"location": k, "type": "country", "count": 1000} for k in known
                                             if k.lower().startswith(q)]})
        if path == "/search/contacts":
            return self.search(request)
        if path == "/contacts/research":
            return self.research(request)
        if path == "/contacts/research/poll":
            return self.poll(request)
        if path == "/contacts" and request.method == "GET":
            page, limit = int(request.url.params.get("page", 1)), int(request.url.params.get("limit", 500))
            recs = [self.saved[self.org()][k] for k in sorted(self.saved.get(self.org(), {}))]
            return self._resp(200, {"data": recs[(page - 1) * limit: page * limit]})
        return self._resp(404, {"message": "not found"})

    def _match(self, p, body):
        def incl(field, value):
            vals = body.get(field) or []
            inc = [v for v in vals if not str(v).startswith("-")]
            exc = [v[1:] for v in vals if str(v).startswith("-")]
            return (not inc or value in inc) and value not in exc
        if not incl("contactCountry", p["country"]):
            return False
        if body.get("companyDomain") and p["domain"] not in body["companyDomain"] and not (
                self.leak_domains and p["pid"] % 9 == 1):
            return False                      # leak_domains: Seamless also returns some other companies
        if body.get("companySize") is not None and p["size"] not in body["companySize"]:
            return False
        if body.get("industry") and not set(body["industry"]) & set(p["industries"]):
            return False
        if body.get("seniority") and p["seniority"] not in body["seniority"]:
            return False
        if body.get("titlesExactMatch") and p["title"] not in (body.get("jobTitle") or []):
            return False
        if body.get("technologies"):
            want = set(body["technologies"])
            have = set(p["techs"])
            if (body.get("technologiesIsOr") and not want & have) or (not body.get("technologiesIsOr") and not want <= have):
                return False
        if body.get("lastModifiedAfter") and p["lastModifiedAt"][:10] < body["lastModifiedAfter"][:10]:
            return False
        return True

    def search(self, request):
        body = json.loads(request.content)
        self.searches.append((self.cur, body))
        pool = [p for p in self.people if self._match(p, body)]
        skey = json.dumps({k: v for k, v in body.items() if k not in ("limit", "nextToken")}, sort_keys=True)
        start = 0
        if body.get("nextToken"):
            try:
                tok = json.loads(base64.b64decode(body["nextToken"]))
            except Exception:
                return self._resp(400, {"message": "bad token"})
            if tok["k"] != skey or tok["key"] != self.cur:
                return self._resp(400, {"message": "token does not match search"})
            if self.token_ttl is not None and self.clock() - tok["t"] > self.token_ttl:
                return self._resp(400, {"message": "token expired"})
            start = tok["o"]
        if self.balance_of(self.cur) < 1:
            return self._resp(422, {"code": "insufficientCredits", "msg": "no credits"})
        limit = int(body.get("limit") or 50)
        limit = min(limit, 100, self.balance_of(self.cur) * 50)     # shortened to what the balance can pay for
        page = pool[start:start + limit]
        self.search_n += 1
        rows = []
        for p in page:
            sid = f"s{self.search_n}-{p['pid']}-{self.rnd.randint(1000, 9999)}"
            self.sid_to_pid[sid] = p["pid"]
            self.sid_key[sid] = self.cur
            rows.append(self.row(p, sid))
        if rows:
            self.charge("search", -(-len(rows) // 50))
        more = start + len(page) < len(pool)
        tok = base64.b64encode(json.dumps({"k": skey, "o": start + len(page), "t": self.clock(),
                                           "key": self.cur}).encode()).decode() if more else None
        return self._resp(200, {"data": rows, "supplementalData": {"isMore": more, "total": len(pool),
                                                                   "nextToken": tok}})

    def _find_clue(self, clue):
        """2.3: who a LinkedIn / name + company lookup is about (None = Seamless doesn't know them)."""
        li = (clue.get("liProfileUrl") or "").lower()
        m = re.search(r"linkedin\.com/(?:in|pub)/([^/?#\s]+)", li)
        if m:
            slug_ = m.group(1).rstrip("/")
            for p in self.people:
                pm = re.search(r"linkedin\.com/(?:in|pub)/([^/?#\s]+)", (p["liUrl"] or "").lower())
                if pm and pm.group(1).rstrip("/") == slug_:
                    return p["pid"]
            return None
        name = " ".join((clue.get("contactName") or "").lower().split())
        co = " ".join((clue.get("companyName") or "").lower().split())
        hits = [p for p in self.people if p["name"].lower() == name and
                (p["company"].lower() == co or (p["domain"] and p["domain"].split(".")[0] == co.replace(" ", "")))]
        return hits[0]["pid"] if len(hits) == 1 else None

    def price(self, body):
        """2.8.3: credits a person, as Seamless prices researchTypes: 1 for the email, 5 for the phone. Not given =
        the user's Contact Data setting (Full Contact unless set to Emails only)."""
        types = body.get("researchTypes")
        if self.cur in self.ignore_research_types or not types:
            types = ["email"] if self.contact_data.get(self.cur) == "email" and self.cur not in \
                self.ignore_research_types else ["email", "phone"]
        return (1 if "email" in types else 0) + (5 if "phone" in types else 0)

    def refused(self, body):
        code = self.refuse_email_only.get(self.cur)
        if code and body.get("researchTypes") and "phone" not in body["researchTypes"]:
            return self._resp(403, {"code": code, "message": f"{code}: requested research components not allowed"})
        return None

    def research_clues(self, body):
        clues = body.get("contacts") or []
        self.clue_lookups += len(clues)
        done = self.researched_in(self.org())
        found = [self._find_clue(c) for c in clues]
        each = self.price(body)
        cost = each * sum(1 for pid in found if pid is None or pid not in done)
        if self.balance_of(self.cur) < cost:
            return self._resp(422, {"code": "insufficientCredits", "msg": "no credits"})
        ids = []
        for pid in found:
            rid = f"r{len(self.requests)}c{self.rnd.randint(100, 999)}"
            dup = pid is not None and pid in done
            if not dup:
                self.charge("research", each)       # a lookup from your file is charged, found or not
                if pid is not None:
                    done[pid] = done.get(pid, 0) + 1
            self.requests[rid] = {"sid": None, "pid": pid, "dup": dup, "polls": 0, "clue": True,
                                  "need": self.rnd.randint(1, 4) if self.chaos_poll else 1}
            self.rid_key[rid] = self.cur
            ids.append(rid)
        return self._resp(202, {"success": True, "requestIds": ids})

    def research(self, request):
        body = json.loads(request.content)
        self.research_bodies.append((self.cur, body))
        no = self.refused(body)
        if no is not None:
            return no
        if self.extra_spend.get(self.cur):
            self.charge("outside", self.extra_spend.pop(self.cur))     # someone else used this Seamless user
        if body.get("contacts") is not None:
            return self.research_clues(body)
        sids = body.get("searchResultIds") or []
        if len(sids) > 500:
            return self._resp(400, {"message": "max 500"})
        fail = self.research_fail_next
        if fail == "500_before_charge":
            self.research_fail_next = None
            return self._resp(500, {"message": "boom"})
        foreign = [s for s in sids if s in self.sid_key and self.sid_key[s] != self.cur]
        if foreign:
            self.foreign_sid_rejected += len(foreign)
            return self._resp(400, {"message": f"{len(foreign)} searchResultIds not found for this account"})
        done = self.researched_in(self.org())
        new = [s for s in sids if self.sid_to_pid.get(s) is not None and self.sid_to_pid[s] not in done]
        each = self.price(body)
        if self.balance_of(self.cur) < len(new) * each:
            return self._resp(422, {"code": "insufficientCredits", "msg": "no credits"})
        ids = []
        for sid in sids:
            pid = self.sid_to_pid.get(sid)
            rid = f"r{len(self.requests)}x{self.rnd.randint(100, 999)}"
            dup = pid in done
            if pid is not None and not dup:
                self.charge("research", each)
                done[pid] = done.get(pid, 0) + 1
            self.requests[rid] = {"sid": sid, "pid": pid, "dup": dup, "polls": 0,
                                  "need": self.rnd.randint(1, 4) if self.chaos_poll else 1}
            self.rid_key[rid] = self.cur
            ids.append(rid)
        if fail in ("500_after_charge", "timeout_after_charge"):
            # Seamless did the research anyway: the people land in your saved contacts.
            for rid in ids:
                self._complete(self.requests[rid])
        if fail == "500_after_charge":
            self.research_fail_next = None
            return self._resp(500, {"message": "boom after charging"})
        if fail == "timeout_after_charge":
            self.research_fail_next = None
            raise httpx.ReadTimeout("read timed out", request=request)
        if self.shuffle_request_ids:
            self.rnd.shuffle(ids)
        return self._resp(202, {"success": True, "requestIds": ids})

    def _complete(self, req):
        """Research finished: people with an email are now in that organization's saved contacts."""
        pid = req["pid"]
        if pid is None or req["dup"] or pid % 11 == 0:
            return
        rec = self.record(self.by_pid[pid])
        if rec.get("email"):
            self.saved.setdefault(self.org(), {})[pid] = rec

    def poll(self, request):
        rids = request.url.params.get("requestIds", "").split(",")
        assert len(rids) <= 500
        out = []
        for rid in rids:
            req = self.requests.get(rid)
            if not req or self.rid_key.get(rid) != self.cur:
                continue
            if self.chaos_poll and self.rnd.random() < 0.3:
                continue
            req["polls"] += 1
            pid = req["pid"]
            row = {"requestId": rid, "searchResultId": req["sid"]}
            if (self.chaos_poll and self.rnd.random() < 0.25) or self.drop_sid or req.get("clue"):
                row.pop("searchResultId")
            if pid is None and req.get("clue"):
                row.update(status="not found", message="")
            elif pid is None:
                row.update(status="error", message="unknown search result")
            elif req["polls"] < req["need"] or pid in self.slow_pids:
                row.update(status=self.rnd.choice(["queued", "researching"]))
            elif req["dup"]:
                row.update(status="duplicate")
            elif pid % 11 == 0:
                row.update(status="not found", message="")
            else:
                row.update(status="done", contact=self.record(self.by_pid[pid]))
                self._complete(req)
            out.append(row)
            if self.chaos_poll and self.rnd.random() < 0.1:
                out.append(dict(row))
        if self.chaos_poll:
            self.rnd.shuffle(out)
        return self._resp(200, {"success": True, "data": out})


class FakeMillionVerifier:
    """MillionVerifier: 'ok' only for mailboxes that really exist; catch-all companies say 'catch_all' for anything."""

    def __init__(self, seamless_fake, credits=50_000, key="mv-key-7d3e"):
        self.s = seamless_fake
        self.credits = credits
        self.key = key
        self.checks = []                  # every paid check: email
        self.credit_calls = 0
        self.fail_next = []               # list of: "error" | "timeout" | "500" | "no_credits" | "garbage"
        self.unknown_domains = set()
        self.accept_all_domains = set()   # 2.2: servers that say "ok" to any address (some mail filters do)
        # 2.8.4: where the account's credits sit. "plain": all in 'credits'. "bulk": in 'bulk_credits', with
        # 'credits' (and the number each check sends back) stuck at `small` - G's real account. "total": 'credits'
        # and 'bulk_credits' both show the same whole balance. "api_small": checks may only use 'credits' (`small`);
        # 'bulk_credits' can't be used for checks.
        self.bucket_mode = "plain"
        self.small = 1
        self.refused = 0

    def balance_body(self):
        m = self.bucket_mode
        if m == "bulk" or m == "api_small":
            return {"credits": self.small, "bulk_credits": self.credits, "renewing_credits": 0, "plan": 4}
        if m == "total":
            return {"credits": self.credits, "bulk_credits": self.credits, "renewing_credits": 0, "plan": 4}
        return {"credits": self.credits, "bulk_credits": 0, "renewing_credits": 0, "plan": 4}

    def handler(self, request: httpx.Request):
        path = request.url.path.rstrip("/")
        params = request.url.params
        if params.get("api") != self.key:
            return httpx.Response(200, json={"error": "invalid_api_key", "credits": 0})
        if path.endswith("/credits"):
            self.credit_calls += 1
            return httpx.Response(200, json=self.balance_body())
        email = (params.get("email") or "").lower()
        if self.fail_next:
            mode = self.fail_next.pop(0)
            if mode == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if mode == "500":
                return httpx.Response(500, text="boom")
            if mode == "garbage":
                return httpx.Response(200, text="<html>")
            if mode == "no_credits":
                return httpx.Response(200, json={"email": email, "result": "error", "error": "Insufficient credits",
                                                 "credits": 0})
            return httpx.Response(200, json={"email": email, "result": "error", "resultcode": 4,
                                             "error": "Internal error"})
        pool = self.small if self.bucket_mode == "api_small" else self.credits
        if pool < 1:
            self.refused += 1
            return httpx.Response(200, json={"email": email, "result": "error", "error": "Insufficient credits",
                                             "credits": 0})
        if self.bucket_mode == "api_small":
            self.small -= 1
        else:
            self.credits -= 1
        self.checks.append(email)
        domain = email.split("@")[-1]
        if domain in self.unknown_domains:
            res, code = "unknown", 3
        elif domain in self.accept_all_domains:
            res, code = "ok", 1
        elif is_catch_all(domain):
            res, code = "catch_all", 2
        elif email in self.s.mailboxes:
            res, code = "ok", 1
        else:
            res, code = "invalid", 6
        return httpx.Response(200, json={"email": email, "quality": "good", "result": res, "resultcode": code,
                                         "subresult": "", "free": False, "role": False, "didyoumean": "",
                                         "credits": self.small if self.bucket_mode in ("bulk", "api_small")
                                         else self.credits, "executiontime": 1, "error": "", "livemode": True})


class FakeClaude:
    def __init__(self):
        self.calls = 0

    def handler(self, request: httpx.Request):
        self.calls += 1
        if request.headers.get("x-api-key") != "claude-key":
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        data = {"name": "Israel CTOs", "target": 300, "notes": ["Read 'tech leaders' as CTO and VP Engineering."],
                "filters": {"jobTitle": {"in": ["CTO", "Chief Technology Officer"], "out": ["intern"]},
                            "contactCountry": {"in": ["Israel"]},
                            "companySize": {"in": ["2 - 10", "11 - 50", "51 - 200", "201 - 500", "Bogus"]},
                            "industry": {"in": ["Not A Real Industry", "Computer Software"]}}}
        return httpx.Response(200, json={"content": [{"type": "tool_use", "id": "t1", "name": "set_search",
                                                      "input": data}]})



class FakeIcypeas:
    """Icypeas (2.5): bulk email lookups answered in the background, read later; a people database with extra people
    Seamless doesn't have (every 3rd company). Charges 1 credit per email found (DEBITED), sometimes for a miss
    (DEBITED_NOT_FOUND, as Icypeas documents), nothing for NOT_FOUND, and 0.02 per person a people search returns.
    Some emails are only 'probable' (not used by default); some answers are at another company's domain (a trap)."""

    def __init__(self, seamless_fake, credits=5000.0, key="icy-key-4b2e9a"):
        self.s = seamless_fake
        self.credits = float(credits)
        self.key = key
        self.charged = 0.0
        self.calls = 0
        self.jobs = {}                       # file -> [item]
        self.asked = []                      # contact ids looked up (externalIds)
        self.searches = []
        self.reads = 0
        self.fail_next = []                  # "500" | "timeout" | "garbage" | "429" | "unpaid"
        self.clock = lambda: 0.0
        self.read_limit = None               # e.g. 30 reads a minute -> 429 beyond
        self.read_log = []
        self.need_reads = 1                  # reads before a lookup is finished
        self.extra = []
        doms = sorted({p["domain"] for p in seamless_fake.people if p["domain"]})
        n = 60000
        firsts = ["Kara", "Leo", "Mina", "Ravi", "Tess", "Ugo"]
        lasts = ["Novak", "Ortiz", "Pryce", "Quinn", "Reyes", "Sato"]
        titles = ["CTO", "VP Engineering", "Head of IT", "Engineering Intern", "Director of Engineering", "Recruiter"]
        for i, d in enumerate(doms):
            if i % 3:
                continue
            co = next(p["company"] for p in seamless_fake.people if p["domain"] == d)
            for k in range(3):
                n += 1
                f, l = firsts[(i + k) % 6], lasts[(i * 2 + k) % 6]
                p = {"pid": n, "first": f, "last": l, "name": f"{f} {l}", "company": co, "domain": d,
                     "title": titles[(i + k) % 6], "seniority": "C-Level" if k == 0 else "VP", "department": "Engineering",
                     "country": "United States" if (i + k) % 5 else "Canada", "liUrl": f"https://www.linkedin.com/in/{f.lower()}-{n}/",
                     "industries": [], "size": "", "techs": [], "lastModifiedAt": "2026-08-01 10:00:00",
                     "email": f"{f.lower()}.{l.lower()}{n}@{d}"}
                self.extra.append(p)
                seamless_fake.by_pid[n] = p
                seamless_fake.mailboxes[p["email"]] = n

    def covers(self, pid):
        return (pid >= 60000 or pid % 3 != 0)

    def certainty(self, pid):
        return "probable" if pid % 13 == 7 else ("very_sure" if pid % 2 else "ultra_sure")

    def _person(self, first, last, dom):
        for p in self.s.people + self.extra:
            if p["first"].lower() == first.lower() and p["last"].lower() == last.lower() and p["domain"] == dom:
                return p
        return None

    def _charge(self, n):
        self.credits -= n
        self.charged = round(self.charged + n, 2)

    def handler(self, request: httpx.Request):
        self.calls += 1
        if request.headers.get("Authorization") != self.key:
            return httpx.Response(401, json={"message": "Unauthorized", "code": "unauthorized_access_error"})
        path = request.url.path.split("/api")[-1]
        body = json.loads(request.content or b"{}")
        if self.fail_next and path != "/find-people/count":
            mode = self.fail_next.pop(0)
            if mode == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if mode == "500":
                return httpx.Response(500, text="boom")
            if mode == "garbage":
                return httpx.Response(200, text="<html>")
            if mode == "429":
                return httpx.Response(429, json={"code": "rate_limit_exceeded_error"})
            if mode == "unpaid":
                return httpx.Response(200, json={"success": False, "validationErrors": [
                    {"code": "unpaid_subscription_error", "humanReadableMessage": "Your subscription is unpaid"}]})
        if path == "/find-people/count":
            return httpx.Response(200, json={"success": True, "total": 1234})
        if path == "/a/actions/subscription-information":
            return httpx.Response(200, json={"success": True, "subscription": {"plan": "basic",
                                                                               "credits": {"remaining": self.credits}}})
        if path == "/bulk-search":
            data = body.get("data") or []
            ext = ((body.get("custom") or {}).get("externalIds")) or []
            assert body.get("task") == "email-search" and len(data) <= 5000 and len(ext) == len(data)
            file = f"file{len(self.jobs) + 1}"
            items = []
            for i, (f, l, d) in enumerate(data):
                self.asked.append(ext[i])
                items.append({"_id": f"{file}-{i}", "order": i, "status": "NONE", "reads": 0, "in": (f, l, d),
                              "userData": {"externalId": ext[i]}})
            self.jobs[file] = items
            return httpx.Response(200, json={"success": True, "status": "NONE", "file": file})
        if path == "/bulk-single-searchs/read":
            t = self.clock()
            self.read_log = [x for x in self.read_log if t - x < 60] + [t]
            if self.read_limit and len(self.read_log) > self.read_limit:
                return httpx.Response(429, json={"code": "rate_limit_exceeded_error"})
            self.reads += 1
            items = self.jobs.get(body.get("file")) or []
            out = []
            for it in items[: int(body.get("limit") or 10)]:
                it["reads"] += 1
                if it["status"] == "NONE" and it["reads"] >= self.need_reads:
                    self._finish(it)
                res = {k: v for k, v in it.items() if k not in ("reads", "in", "pid")}
                out.append(res)
            return httpx.Response(200, json={"success": True, "items": out, "total": len(items)})
        if path == "/find-people":
            return self.find(body)
        return httpx.Response(404, json={"message": "not found"})

    def _finish(self, it):
        f, l, d = it["in"]
        p = self._person(f, l, d)
        if not p or not self.covers(p["pid"]) or p["email"] not in self.s.mailboxes:
            if p and p["pid"] % 23 == 4:
                it["status"] = "DEBITED_NOT_FOUND"
                self._charge(1)
            else:
                it["status"] = "NOT_FOUND"
            it["results"] = {"firstname": f, "lastname": l, "emails": []}
            return
        email = p["email"]
        if p["pid"] % 37 == 5:                       # the trap: an address at another company
            email = email.split("@")[0] + "@elsewhere-example.com"
        it["status"] = "DEBITED"
        self._charge(1)
        it["pid"] = p["pid"]
        it["results"] = {"firstname": f, "lastname": l, "emails": [{"email": email, "certainty": self.certainty(p["pid"]),
                                                                    "mxProvider": "google"}]}

    def find(self, body):
        q = body.get("query") or {}
        self.searches.append(q)
        sites = set((q.get("currentCompanyWebsite") or {}).get("include") or [])
        inc = [t.lower() for t in ((q.get("currentJobTitle") or {}).get("include") or [])]
        exc = [t.lower() for t in ((q.get("currentJobTitle") or {}).get("exclude") or [])]
        loc = set((q.get("location") or {}).get("include") or [])
        code = {"United States": "US", "Canada": "CA", "Israel": "IL", "Germany": "DE"}
        pool = [p for p in self.s.people + self.extra if p["domain"] in sites and self.covers(p["pid"])]
        if inc:
            pool = [p for p in pool if any(t in p["title"].lower() for t in inc)]
        if exc:
            pool = [p for p in pool if not any(t in p["title"].lower() for t in exc)]
        if loc:
            pool = [p for p in pool if code.get(p["country"]) in loc]
        pool.sort(key=lambda p: p["pid"])
        pag = body.get("pagination") or {}
        size = min(200, int(pag.get("size") or 100))
        start = int(str(pag.get("token") or "t0")[1:])
        chunk = pool[start:start + size]
        self._charge(round(0.02 * len(chunk), 2))
        leads = [{"firstname": p["first"], "lastname": p["last"], "fullname": p["name"], "lastJobTitle": p["title"],
                  "lastCompanyName": p["company"], "lastCompanyWebsite": p["domain"], "profileUrl": p["liUrl"],
                  "country": code.get(p["country"], p["country"])} for p in chunk]
        nxt = f"t{start + size}" if start + size < len(pool) else None
        return httpx.Response(200, json={"success": True, "total": len(pool), "leads": leads,
                                         "pagination": {"size": size, "token": nxt}})


class FakeProspeo:
    """Prospeo (2.9) as documented: /bulk-enrich-person answers at once (1 credit per VERIFIED email returned, nothing
    for no match, nothing for the same person again within 90 days, 10 credits for a mobile, which Lead Puller must
    never ask for); /search-person returns 25 people a page (1 credit if any, NO_RESULTS and nothing if none, free for
    the same page within 30 days); /account-information is free. Its database has extra people Seamless doesn't have
    (every 3rd company); it has no email for every 4th person; some emails are at another company's domain (a trap)."""

    def __init__(self, seamless_fake, credits=5000, key="pro-key-9c1f3d77"):
        self.s = seamless_fake
        self.credits = int(credits)
        self.key = key
        self.charged = 0
        self.calls = 0
        self.enriched = {}                   # pid -> clock time of the charged enrichment (90-day rule)
        self.asked = []                      # identifiers looked up
        self.searches = []                   # bodies
        self.search_seen = {}                # (filters, page) -> time (30-day free repeat)
        self.mobile_asked = 0                # any request that would pay for a mobile number
        self.fail_next = []                  # "429" | "500" | "timeout" | "garbage" | "no_credits" | "bad_key"
        self.location_invalid = False        # answer INVALID_FILTERS when person_location_search is sent
        self.clock = lambda: 0.0
        self.extra = []
        doms = sorted({p["domain"] for p in seamless_fake.people if p["domain"]})
        n = 70000
        firsts = ["Ana", "Ben", "Cal", "Dev", "Eve", "Fin"]
        lasts = ["Abbott", "Banks", "Cole", "Drake", "Ellis", "Frost"]
        titles = ["CEO", "COO", "Owner", "Office Manager", "Intern", "President"]
        for i, d in enumerate(doms):
            if i % 3 != 1:
                continue
            co = next(p["company"] for p in seamless_fake.people if p["domain"] == d)
            for k in range(3):
                n += 1
                f, l = firsts[(i + k) % 6], lasts[(i * 2 + k) % 6]
                p = {"pid": n, "first": f, "last": l, "name": f"{f} {l}", "company": co, "domain": d,
                     "title": titles[(i + k) % 6], "seniority": "C-Level" if k == 0 else "VP", "department": "Operations",
                     "country": "United States" if (i + k) % 5 else "Canada",
                     "liUrl": f"https://www.linkedin.com/in/{f.lower()}-{l.lower()}-{n}/", "industries": [], "size": "",
                     "techs": [], "lastModifiedAt": "2026-08-01 10:00:00", "email": f"{f.lower()}.{l.lower()}{n}@{d}"}
                self.extra.append(p)
                seamless_fake.by_pid[n] = p
                seamless_fake.mailboxes[p["email"]] = n

    def has_email(self, p):
        return p["pid"] >= 70000 or p["pid"] % 4 != 0

    def _all(self):
        return self.s.people + self.extra

    def _charge(self, n):
        self.credits -= n
        self.charged += n

    def _person_obj(self, p, email=None):
        out = {"person_id": f"pp{p['pid']}", "first_name": p["first"], "last_name": p["last"], "full_name": p["name"],
               "current_job_title": p["title"], "linkedin_url": p["liUrl"],
               "location": {"country": p["country"], "country_code": {"United States": "US", "Canada": "CA"}.get(p["country"], "")},
               "email": {"status": "UNAVAILABLE", "revealed": False, "email": None},
               "mobile": {"status": "UNAVAILABLE", "revealed": False}}
        if email:
            out["email"] = {"status": "VERIFIED", "revealed": True, "email": email, "verification_method": "SMTP"}
        return out

    def _company_obj(self, p):
        return {"name": p["company"], "website": f"https://www.{p['domain']}", "domain": p["domain"]}

    def _find(self, it):
        if it.get("person_id"):
            pid = int(str(it["person_id"])[2:])
            return self.s.by_pid.get(pid)
        if it.get("linkedin_url") and not (it.get("first_name") and it.get("company_website")):
            for p in self._all():
                if p["liUrl"].rstrip("/") == it["linkedin_url"].rstrip("/"):
                    return p
            return None
        f, l, d = (it.get("first_name") or "").lower(), (it.get("last_name") or "").lower(), it.get("company_website")
        for p in self._all():
            if p["first"].lower() == f and p["last"].lower() == l and p["domain"] == d:
                return p
        return None

    def handler(self, request: httpx.Request):
        self.calls += 1
        if request.headers.get("X-KEY") != self.key:
            return httpx.Response(400, json={"error": True, "error_code": "INVALID_API_KEY"})
        path = request.url.path
        body = json.loads(request.content or b"{}") if request.method == "POST" else {}
        if self.fail_next and path != "/account-information":
            mode = self.fail_next.pop(0)
            if mode == "timeout":
                raise httpx.ReadTimeout("timed out", request=request)
            if mode == "500":
                return httpx.Response(500, text="boom")
            if mode == "garbage":
                return httpx.Response(200, text="<html>")
            if mode == "429":
                return httpx.Response(429, json={"error": True, "error_code": "Rate limit exceeded"})
            if mode == "no_credits":
                return httpx.Response(400, json={"error": True, "error_code": "INSUFFICIENT_CREDITS"})
        if path == "/account-information":
            return httpx.Response(200, json={"error": False, "response": {
                "current_plan": "STARTER", "current_team_members": 1, "remaining_credits": self.credits,
                "used_credits": self.charged, "next_quota_renewal_days": 25}})
        if path == "/bulk-enrich-person":
            if body.get("enrich_mobile") or body.get("only_verified_mobile"):
                self.mobile_asked += 1
            assert body.get("only_verified_email") is True, "Lead Puller must only pay for verified emails"
            data = body.get("data") or []
            assert 1 <= len(data) <= 50
            matched, not_matched, invalid, cost = [], [], [], 0
            now = self.clock()
            for it in data:
                ident = str(it.get("identifier"))
                self.asked.append(ident)
                ok_input = it.get("person_id") or it.get("linkedin_url") or (
                    it.get("first_name") and it.get("last_name") and it.get("company_website"))
                if not ok_input:
                    invalid.append(ident)
                    continue
                p = self._find(it)
                if not p or not self.has_email(p) or p["email"] not in self.s.mailboxes:
                    not_matched.append(ident)
                    continue
                email = p["email"]
                if p["pid"] % 37 == 5:                    # the trap: an address at another company
                    email = email.split("@")[0] + "@elsewhere-example.com"
                if p["pid"] not in self.enriched or now - self.enriched[p["pid"]] > 90 * 86400:
                    if self.credits < 1:
                        return httpx.Response(400, json={"error": True, "error_code": "INSUFFICIENT_CREDITS"})
                    self.enriched[p["pid"]] = now
                    cost += 1
                matched.append({"identifier": ident, "person": self._person_obj(p, email), "company": self._company_obj(p)})
            self._charge(cost)
            return httpx.Response(200, json={"error": False, "total_cost": cost, "matched": matched,
                                             "not_matched": not_matched, "invalid_datapoints": invalid})
        if path == "/search-person":
            self.searches.append(body)
            f = body.get("filters") or {}
            if self.location_invalid and f.get("person_location_search"):
                return httpx.Response(400, json={"error": True, "error_code": "INVALID_FILTERS"})
            sites = set((((f.get("company") or {}).get("websites") or {}).get("include")) or [])
            inc = [t.lower() for t in ((f.get("person_job_title") or {}).get("include") or [])]
            exc = [t.lower() for t in ((f.get("person_job_title") or {}).get("exclude") or [])]
            loc = set(((f.get("person_location_search") or {}).get("include")) or [])
            pool = [p for p in self._all() if p["domain"] in sites]
            if inc:
                pool = [p for p in pool if any(t in p["title"].lower() for t in inc)]
            if exc:
                pool = [p for p in pool if not any(t in p["title"].lower() for t in exc)]
            if loc:
                pool = [p for p in pool if p["country"] in loc]
            pool.sort(key=lambda p: p["pid"])
            page = int(body.get("page") or 1)
            chunk = pool[(page - 1) * 25: page * 25]
            if not chunk:
                return httpx.Response(400, json={"error": True, "error_code": "NO_RESULTS"})
            sig = (json.dumps(f, sort_keys=True), page)
            now = self.clock()
            free = sig in self.search_seen and now - self.search_seen[sig] < 30 * 86400
            if not free:
                if self.credits < 1:
                    return httpx.Response(400, json={"error": True, "error_code": "INSUFFICIENT_CREDITS"})
                self.search_seen[sig] = now
                self._charge(1)
            total_page = (len(pool) + 24) // 25
            return httpx.Response(200, json={"error": False, "free": free,
                                             "results": [{"person": self._person_obj(p), "company": self._company_obj(p)}
                                                         for p in chunk],
                                             "pagination": {"current_page": page, "per_page": 25,
                                                            "total_page": total_page, "total_count": len(pool)}})
        return httpx.Response(404, json={"error": True, "error_code": "NOT_FOUND"})
