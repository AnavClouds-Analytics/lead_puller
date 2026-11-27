"""2.8.1: the AnavMail download always ends with lp_email_source and lp_verified_at, so AnavMail 2.1+ doesn't pay
MillionVerifier again for a guessed email checked here in the last few days."""
import csv
import io
from datetime import datetime, timezone

from app import db
from tests.conftest import add_verifier, run
from tests.test_guessing import company_domains, start_list


def rows_of(text):
    return list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))


def test_anavmail_csv_says_which_emails_were_guessed_and_when(env):
    client, fake, clock = env
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 40))
    run(client, pid)
    r = client.get(f"/api/pulls/{pid}/download?kind=anavmail")
    assert r.status_code == 200
    rows = rows_of(r.text)
    assert list(rows[0])[-2:] == ["lp_email_source", "lp_verified_at"]
    guessed = [x for x in rows if x["lp_email_source"] == "guessed"]
    other = [x for x in rows if x["lp_email_source"] != "guessed"]
    assert guessed and other
    for x in guessed:                                   # the real MillionVerifier 'ok' check, never a reused answer
        at = datetime.strptime(x["lp_verified_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        v = db.q1("SELECT MAX(at) at FROM verify_log WHERE email=? AND result='ok' AND COALESCE(cached,0)=0", (x["email"],))
        assert v["at"] and abs(at.timestamp() - v["at"]) < 1
    assert all(x["lp_verified_at"] == "" for x in other)
    assert {x["lp_email_source"] for x in other} <= {"seamless", "icypeas", "already", "prospeo", ""}
    # chosen columns stay, in their order, and the two are added once at the end
    r = client.get(f"/api/pulls/{pid}/download?kind=anavmail&columns=email,company,lp_verified_at")
    assert list(rows_of(r.text)[0]) == ["email", "company", "lp_email_source", "lp_verified_at"]
    # Excel and the other downloads are unchanged
    r = client.get(f"/api/pulls/{pid}/download?kind=all&format=csv&columns=email,email_source")
    assert list(rows_of(r.text)[0]) == ["email", "email_source"]


def test_a_cached_answer_keeps_the_date_of_the_real_check(env):
    client, fake, clock = env
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 20))
    run(client, pid)
    rows = rows_of(client.get(f"/api/pulls/{pid}/download?kind=anavmail").text)
    g = next(x for x in rows if x["lp_email_source"] == "guessed")
    real = db.q1("SELECT MAX(at) at FROM verify_log WHERE email=? AND result='ok' AND cached=0", (g["email"],))["at"]
    db.x("INSERT INTO verify_log(at,pull_id,contact_id,email,result,cached) VALUES(?,?,?,?,?,1)",
         (real + 86400 * 3, pid, None, g["email"], "ok"))
    rows = rows_of(client.get(f"/api/pulls/{pid}/download?kind=anavmail").text)
    assert next(x for x in rows if x["email"] == g["email"])["lp_verified_at"] == g["lp_verified_at"]
