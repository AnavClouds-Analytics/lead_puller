"""2.8.2: a company list's signal goes to AnavMail as signal_type, signal_detail and signal_date (its personal openings
use them). Nothing else in a pull changes."""
import csv
import io
import sqlite3

from app import companies, db
from tests.conftest import add_verifier, run
from tests.test_guessing import company_domains


def rows_of(text):
    return list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))


def upload(client, text, name="list.csv"):
    r = client.post("/api/companies/upload", files={"file": (name, text.encode(), "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def test_kind_and_date_are_read_from_the_file(env):
    client, fake, clock = env
    out = upload(client, "website,job_title,posted_at,type\nacme.com,Salesforce Developer,2026-11-02T10:00:00Z,Private\n"
                         "beta.io,Senior Salesforce Admin,11/20/2026,Public\nnosignal.com,,2026-11-01,Private\n")
    it = {i["domain"]: i for i in out["items"]}
    assert it["acme.com"]["signal"] == "Salesforce Developer" and it["acme.com"]["signal_type"] == "Hiring"
    assert it["acme.com"]["signal_date"] == "2026-11-02" and it["beta.io"]["signal_date"] == "2026-11-20"
    assert it["nosignal.com"]["signal_type"] == "" and it["nosignal.com"]["signal_date"] == ""   # no signal, no date
    out = upload(client, "domain,funding_round,announced\ngamma.com,Series B ($20M),\"Mar 3, 2026\"\n")
    g = out["items"][0]
    assert (g["signal_type"], g["signal_date"]) == ("Funding", "2026-03-03")
    out = upload(client, "website,signal,signal_type,signal_date\nd.com,Opened a Dallas office,News,last week\n")
    d = out["items"][0]
    assert (d["signal_type"], d["signal_date"]) == ("News", "last week")          # your own type wins; odd dates kept as written
    out = upload(client, "website,signal\ne.com,Hiring: Salesforce Architect\nf.com,Raised a seed round\ng.com,New CTO\n")
    assert [i["signal_type"] for i in out["items"]] == ["Hiring", "Funding", ""]
    # a pasted list has no signals
    r = client.post("/api/companies/check", json={"text": "h.com\ni.com"}).json()
    assert all(i["signal_type"] == "" for i in r["items"])


def test_signal_dates_never_guessed():
    assert companies.signal_date("2026-01-05") == "2026-01-05"
    assert companies.signal_date("5 Jan 2026") == "2026-01-05"
    assert companies.signal_date("January 2026") == "2026-01-01"
    assert companies.signal_date("soon") == "soon"
    assert companies.signal_date("") == ""
    assert companies.signal_kind("", "role") == "Hiring" and companies.signal_kind("x", "amount") == "Funding"


def test_anavmail_csv_ends_with_the_signal_columns(env):
    client, fake, clock = env
    add_verifier(client)
    doms = company_domains(fake, 12)
    text = "website,job_title,posted_at\n" + "".join(f"{d},Salesforce Developer {i},2026-11-{i + 1:02d}\n" for i, d in enumerate(doms))
    out = upload(client, text)
    ready = [i for i in out["items"] if i["status"] == "ready"]
    # what the New pull page sends
    r = client.post("/api/pulls", json={"filters": {"seniority": {"in": ["C-Level", "VP"]}}, "target": len(ready) * 3,
                                        "max_credits": 2000, "max_per_company": 3, "companies": ready})
    pid = r.json()["id"]
    run(client, pid)
    rows = rows_of(client.get(f"/api/pulls/{pid}/download?kind=anavmail").text)
    assert rows and list(rows[0])[-5:] == ["lp_email_source", "lp_verified_at", "signal_type", "signal_detail", "signal_date"]
    want = {d: (f"Salesforce Developer {i}", f"2026-11-{i + 1:02d}") for i, d in enumerate(doms)}
    hits = 0
    for x in rows:
        dom = next((d for d in want if x["email"].endswith("@" + d)), None)
        if dom:
            hits += 1
            assert (x["signal_type"], x["signal_detail"], x["signal_date"]) == ("Hiring", *want[dom])
    assert hits >= len(rows) // 2
    # chosen columns keep their order; the five go once at the end
    r = client.get(f"/api/pulls/{pid}/download?kind=anavmail&columns=email,signal_type,company")
    assert list(rows_of(r.text)[0]) == ["email", "company", "lp_email_source", "lp_verified_at", "signal_type",
                                        "signal_detail", "signal_date"]
    # the old "signal" column is still there for anyone who picks it, unchanged
    r = client.get(f"/api/pulls/{pid}/download?kind=anavmail&columns=email,signal")
    assert all(x["signal"].startswith("Salesforce Developer") for x in rows_of(r.text))
    # Run again keeps the kind and date
    r = client.post(f"/api/pulls/{pid}/rerun")
    assert r.status_code == 200, r.text
    nid = r.json()["id"]
    if True:
        got = db.q("SELECT signal_type, signal_date FROM pull_companies WHERE pull_id=? AND domain=?", (nid, doms[0]))
        assert got and got[0]["signal_type"] == "Hiring" and got[0]["signal_date"] == "2026-11-01"


def test_a_pull_without_signals_is_unchanged(env):
    client, fake, clock = env
    add_verifier(client)
    from tests.test_guessing import start_list
    pid = start_list(client, company_domains(fake, 10))
    run(client, pid)
    rows = rows_of(client.get(f"/api/pulls/{pid}/download?kind=anavmail").text)
    assert list(rows[0])[-2:] == ["lp_email_source", "lp_verified_at"] and "signal_type" not in rows[0]


def test_pulls_made_before_2_8_2_still_export_a_kind(env):
    client, fake, clock = env
    add_verifier(client)
    from tests.test_guessing import start_list
    doms = company_domains(fake, 8)
    pid = start_list(client, doms, signals={d: "Hiring: Salesforce Developer" for d in doms})
    run(client, pid)
    db.x("UPDATE pull_companies SET signal_type='', signal_date='' WHERE pull_id=?", (pid,))     # as an old pull
    rows = rows_of(client.get(f"/api/pulls/{pid}/download?kind=anavmail").text)
    assert rows and all(x["signal_type"] == "Hiring" and x["signal_detail"] == "Hiring: Salesforce Developer"
                        and x["signal_date"] == "" for x in rows if x["signal_detail"])


def test_old_database_gets_the_columns(tmp_path):
    p = tmp_path / "old.db"
    con = sqlite3.connect(p)
    con.executescript("CREATE TABLE pull_companies(id INTEGER PRIMARY KEY, pull_id INTEGER, idx INTEGER, name TEXT, "
                      "domain TEXT, signal TEXT, status TEXT);"
                      "INSERT INTO pull_companies(pull_id,idx,name,domain,signal,status) VALUES(1,0,'A','a.com','Hiring: X','ready');")
    con.commit(); con.close()
    old = db._path
    try:
        db.connect(str(p))
        cols = {r[1] for r in db._conn().execute("PRAGMA table_info(pull_companies)")}
        assert {"signal_type", "signal_date"} <= cols
        assert db.q1("SELECT signal FROM pull_companies WHERE domain='a.com'")["signal"] == "Hiring: X"   # kept
    finally:
        db.connect(old) if old else None
