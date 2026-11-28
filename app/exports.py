"""Downloads: the AnavMail CSV, everything Seamless returned (CSV or Excel), and people without email."""
import csv
import io

from . import db, memory
from .config import cfg

COLUMNS = [
    ("email", "Email", lambda c: c["email"]),
    ("first_name", "First name", lambda c: c["first_name"]),
    ("last_name", "Last name", lambda c: c["last_name"]),
    ("full_name", "Full name", lambda c: c["name"]),
    ("title", "Job title", lambda c: c["title"]),
    ("company", "Company", lambda c: c["company"]),
    ("domain", "Company website", lambda c: c["domain"]),
    ("linkedin", "LinkedIn", lambda c: c["li_url"]),
    ("phone", "Phone", lambda c: c["phone"]),
    ("phone_type", "Phone type", lambda c: c["phone_type"]),
    ("company_phone", "Company phone", lambda c: c["company_phone"]),
    ("city", "City", lambda c: c["city"]),
    ("state", "State / region", lambda c: c["region"]),
    ("country", "Country", lambda c: c["country"]),
    ("industry", "Industry", lambda c: c["industry"]),
    ("company_size", "Company size", lambda c: c["size"]),
    ("seniority", "Seniority", lambda c: c["seniority"]),
    ("department", "Department", lambda c: c["department"]),
    ("email_status", "Email status (Seamless)", lambda c: c["email_status"]),
    ("email_confidence", "Email confidence (Seamless)", lambda c: c["email_confidence"]),
    ("email_2", "Other email 1", lambda c: c["email_2"]),
    ("email_3", "Other email 2", lambda c: c["email_3"]),
    ("technologies", "Technologies", lambda c: c["technologies"]),
    ("email_source", "How we got the email", lambda c: (
        "guessed: common format tried (MillionVerifier: valid)" if c.get("email_source") == "guessed"
        and c.get("guess_how") == "probe" else
        "icypeas search (verified)" if c.get("email_source") == "icypeas" and c.get("icy_search") else
        {"guessed": "guessed (MillionVerifier: valid)", "seamless": "seamless", "icypeas": "icypeas (verified)",
         "prospeo": "prospeo (verified, before 2.5)", "already": "already had"}.get(c.get("email_source") or "", ""))),
    ("signal", "Signal", lambda c: c.get("signal") or ""),
    # 2.8.1: always at the end of the AnavMail CSV, so AnavMail 2.1+ doesn't pay MillionVerifier again for a guessed
    # email checked here in the last few days (older AnavMail versions keep them as ordinary extra columns)
    ("lp_email_source", "Lead Puller: email source", lambda c: (
        "guessed" if c.get("email_source") == "guessed" else (c.get("email_source") or ""))),
    ("lp_verified_at", "Lead Puller: MillionVerifier valid at (UTC)", lambda c: c.get("_mv_ok_at") or ""),
    # 2.8.2: your file's signal split up for AnavMail's personal openings (at the end of the AnavMail CSV when the list had signals)
    ("signal_type", "Signal type", lambda c: c.get("signal_type") or ""),
    ("signal_detail", "Signal detail", lambda c: c.get("signal") or ""),
    ("signal_date", "Signal date", lambda c: c.get("signal_date") or ""),
    ("result", "Seamless result", lambda c: c["research_status"]),
    ("note", "Note", lambda c: c["research_message"]),
]
COL = {k: (label, get) for k, label, get in COLUMNS}
NO_EMAIL_COLUMNS = ["full_name", "first_name", "last_name", "title", "company", "domain", "linkedin", "phone",
                    "phone_type", "company_phone", "city", "state", "country"]


def default_columns():
    cols = [c.strip() for c in cfg.DEFAULT_COLUMNS.split(",") if c.strip() in COL]
    return cols or ["email", "first_name", "last_name", "company"]


def parse_columns(text, default, need_email=False):
    cols = [c.strip() for c in (text or "").split(",") if c.strip() in COL] or list(default)
    if need_email and "email" not in cols:
        cols.insert(0, "email")
    return cols


def cell(v):
    """Text a spreadsheet would run as a formula (= + - @ tab) gets a leading apostrophe."""
    if v is None:
        return ""
    v = str(v)
    if v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def anavmail_rows(pid):
    """Everyone in this pull with a usable email: one row per email, invalid emails and do-not-pull left out."""
    rows = db.q("""SELECT * FROM contacts WHERE pull_id=? AND state='done' AND email IS NOT NULL AND email!=''
                   AND LOWER(COALESCE(email_status,''))!='invalid' AND dup_email=0 ORDER BY id""", (pid,))
    block = memory.Blocklist()
    out, seen = [], set()
    for c in rows:
        e = c["email"].strip().lower()
        if e in seen or block.reason(c["name"], c["company"], c["domain"], c["li_url"], c["email"]):
            continue
        seen.add(e)
        out.append(c)
    return _mv_dates(_signals(pid, out))


ANAVMAIL_TAIL = ["lp_email_source", "lp_verified_at"]
SIGNAL_TAIL = ["signal_type", "signal_detail", "signal_date"]


def anavmail_tail(rows):
    """2.8.2: the columns always at the end of the AnavMail CSV; the signal ones only when someone has a signal."""
    return ANAVMAIL_TAIL + (SIGNAL_TAIL if any(r.get("signal") or r.get("signal_type") for r in rows) else [])


def _mv_dates(rows):
    """2.8.1: when MillionVerifier said 'valid' for each guessed email (the real check, not a reused answer)."""
    import datetime as _dt
    emails = [r["email"].strip().lower() for r in rows if r.get("email_source") == "guessed" and r.get("email")]
    when = {}
    for i in range(0, len(emails), 500):
        chunk = emails[i:i + 500]
        for v in db.q(f"SELECT email, MAX(at) at FROM verify_log WHERE result='ok' AND COALESCE(cached,0)=0 "
                      f"AND email IN ({','.join('?' * len(chunk))}) GROUP BY email", chunk):
            when[v["email"]] = _dt.datetime.fromtimestamp(v["at"], _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for r in rows:
        r = dict(r)
        r["_mv_ok_at"] = when.get((r.get("email") or "").strip().lower(), "") if r.get("email_source") == "guessed" else ""
        out.append(r)
    return out


def _signals(pid, rows):
    """Company lists: each person gets their company's signal from your file (e.g. 'Hiring: Salesforce Developer')."""
    sig = {r["domain"]: r for r in db.q("SELECT domain, signal, signal_type, signal_date FROM pull_companies "
                                          "WHERE pull_id=? AND status='ready'", (pid,))}
    if not sig:
        return rows
    for c in rows:
        d = db.norm_domain(c.get("domain"))
        parts = d.split(".") if d else []
        s = next((sig[".".join(parts[i:])] for i in range(len(parts) - 1) if ".".join(parts[i:]) in sig), None) or {}
        c["signal"], c["signal_type"], c["signal_date"] = s.get("signal") or "", s.get("signal_type") or "", s.get("signal_date") or ""
        if c["signal"] and not c["signal_type"]:            # pulls made before 2.8.2: the kind from the signal's words
            from .companies import signal_kind
            c["signal_type"] = signal_kind(c["signal"])
    return rows


def all_rows(pid):
    return _signals(pid, db.q("SELECT * FROM contacts WHERE pull_id=? AND (submitted_at IS NOT NULL OR "
                              "email_source IN ('guessed','prospeo','icypeas','already')) ORDER BY id", (pid,)))


def no_email_rows(pid):
    return _signals(pid, db.q("""SELECT * FROM contacts WHERE pull_id=? AND (email IS NULL OR email='') AND
                   (state IN ('no_email','failed','timed_out','unconfirmed') OR (submitted_at IS NOT NULL AND
                   state NOT IN ('queued'))) ORDER BY id""", (pid,)))


def to_csv(rows, cols):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for c in rows:
        w.writerow([cell(COL[k][1](c)) for k in cols])
    return ("﻿" + buf.getvalue()).encode("utf-8")


def to_xlsx(rows, cols):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "People"
    ws.append([COL[k][0] for k in cols])
    for c in rows:
        ws.append([cell(COL[k][1](c)) for k in cols])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def safe_name(name, fallback):
    import re
    s = re.sub(r"[^A-Za-z0-9]+", "-", name or "").strip("-")[:60]
    return s or fallback


ENRICH_ADDED = [("email", "Email"), ("email_status", "Email status"), ("source", "How we got the email"),
                ("title", "Job title (found)"), ("linkedin", "LinkedIn (found)"), ("website", "Company website"),
                ("note", "Lead Puller note")]


def enriched_file(header, rows, fmt="csv"):
    """2.3: your own file, same rows and order, with the results added on the right. Returns (bytes, mime, ext)."""
    added = [label for _, label in ENRICH_ADDED]
    names = list(header) + [a if a not in header else f"{a} (Lead Puller)" for a in added]
    data = []
    for r in rows:
        inp = r["input"]
        vals = list(inp) if isinstance(inp, list) else [inp.get(h, "") for h in header]
        vals = (vals + [""] * len(header))[:len(header)]
        data.append([cell(v) for v in vals] + [cell(r.get(k, "")) for k, _ in ENRICH_ADDED])
    if fmt == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Enriched"
        ws.append(names)
        for d in data:
            ws.append(d)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(names)
    w.writerows(data)
    return ("\ufeff" + buf.getvalue()).encode("utf-8"), "text/csv", "csv"
