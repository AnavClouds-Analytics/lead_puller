"""Lead Puller 2.9: Prospeo as the second source after Seamless (email lookups answered at once; people search on
company lists), switched on and off on the Accounts page (not .env), Icypeas switched off once on the first start.

Every money test ends with check_books (Seamless and Prospeo, to the credit, and never a mobile number) and
check_people (nobody paid twice, every email is that person's own real mailbox)."""
import collections
import os

import pytest

from app import db, engine, prospeo
from app.config import APP_VERSION
from tests.conftest import US, add_icypeas, add_prospeo, add_verifier, check_books, check_people, run, start
from tests.test_guessing import company_domains, start_list

TITLES = {"jobTitle": {"in": ["CEO", "COO", "Owner", "President", "Office Manager"]}}


def on(client):
    if os.environ.get("LP_TEST_PROSPEO") != "1":
        add_prospeo(client)


def no_seamless_emails(fake):
    for p in fake.people:
        fake.email_override[p["pid"]] = ""


def finish(client, pid, clock=None):
    p = run(client, pid, until=("done", "paused"), ticks=20000, clock=clock)
    if p["status"] == "paused":
        client.post(f"/api/pulls/{pid}/resume")
        p = run(client, pid, ticks=20000, clock=clock)
    return p


def short_list(fake, n=60):
    extra = {p["domain"] for p in fake.pr.extra}
    return [d for d in company_domains(fake, 300, min_people=1) if d in extra][:n]


# ================================================================ the key and the switches (Accounts page)
def test_key_is_checked_free_and_never_saved_if_wrong(env):
    client, fake, clock = env
    client.delete("/api/prospeo")
    r = client.post("/api/prospeo", json={"api_key": "wrong-key-12345678"})
    assert r.status_code == 400 and "didn't accept" in r.json()["error"]
    assert not prospeo.key()
    st = add_prospeo(client)
    assert st["has_key"] and st["key"] == "•••• 3d77" and st["credits"] == 5000 and st["plan"] == "STARTER"
    assert st["enabled"] and st["search_on"]
    assert fake.pr.charged == 0
    meta = client.get("/api/meta").json()
    assert meta["overview"]["prospeo"]["has_key"] and "pro-key-9c1f3d77" not in str(meta)


def test_switches_are_on_the_accounts_page_not_in_env(env):
    client, fake, clock = env
    on(client)
    st = client.post("/api/prospeo", json={"enabled": False}).json()
    assert not st["enabled"] and prospeo.ready() == (False, "Prospeo is switched off on the Accounts page.")
    no_seamless_emails(fake)
    pid = start(client, US, target=30, max_credits=200)
    finish(client, pid)
    assert fake.pr.calls == 1                            # only the free key check: nobody was looked up
    st = client.post("/api/prospeo", json={"enabled": True, "search_on": False}).json()
    assert st["enabled"] and not st["search_on"] and prospeo.search_ready()[0] is False
    flat = {r["key"] for g in client.get("/api/settings").json()["groups"] for r in g["rows"]}
    assert "PROSPEO_ENABLED" not in flat and "PROSPEO_SEARCH" not in flat and "PROSPEO_MAX_CREDITS_PER_PULL" in flat
    assert client.delete("/api/prospeo").json()["has_key"] is False
    check_books(fake)


def test_icypeas_is_switched_off_once_on_the_first_start(env):
    client, fake, clock = env
    from app import icypeas, main
    add_icypeas(client)
    db.set_meta("icypeas_off_29", None)
    main._switch_icypeas_off_once()
    assert icypeas.ready() == (False, "Icypeas is switched off on the Accounts page.")
    icypeas.set_enabled(True)                            # you can switch it back on, and it stays on
    main._switch_icypeas_off_once()
    assert icypeas.ready()[0] is True
    assert APP_VERSION == "2.9.0"


# ================================================================ email lookups
def test_prospeo_fills_what_seamless_misses_and_books_match(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=60, max_credits=300)
    p = finish(client, pid)
    found = db.q("SELECT * FROM contacts WHERE pull_id=? AND email_source='prospeo'", (pid,))
    assert found and p["prospeo"]["found"] == len(found)
    for c in found:
        owner = fake.mailboxes[c["email"]]
        assert fake.by_pid[owner]["name"] == c["name"] and c["prospeo_state"] == "found"
    assert p["prospeo"]["credits"] == fake.pr.charged > 0
    assert fake.pr.mobile_asked == 0
    check_books(fake)
    check_people(fake)


def test_only_people_seamless_had_no_usable_email_for_are_asked(env):
    client, fake, clock = env
    on(client)
    pid = start(client, US, target=80, max_credits=300)
    finish(client, pid)
    asked = {int(i) for i in fake.pr.asked}
    for c in db.q("SELECT * FROM contacts WHERE id IN (%s)" % ",".join(map(str, asked)) if asked else "SELECT 1 WHERE 0"):
        usable = c["email_source"] == "seamless" and c["email"] and (c["email_status"] or "").lower() != "invalid" \
            and not c["dup_email"]
        assert not usable, c
    check_books(fake)
    check_people(fake)


def test_email_at_another_company_is_never_used(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=200, max_credits=600)
    finish(client, pid)
    assert not db.q1("SELECT 1 x FROM contacts WHERE email LIKE '%elsewhere-example.com'")
    traps = db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_state='mismatch'", (pid,))
    assert traps                                          # the trap was met and refused
    check_books(fake)
    check_people(fake)


def test_never_paid_twice_for_the_same_person(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=40, max_credits=200)
    finish(client, pid)
    asked_once = list(fake.pr.asked)
    charged = fake.pr.charged
    for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_state IN ('found','none')", (pid,)):
        db.x("UPDATE contacts SET prospeo_state=NULL, state='no_email', email=NULL, email_source=NULL WHERE id=?", (c["id"],))
    engine.step(dict(db.get_pull(pid), status="running"))
    assert fake.pr.charged == charged                    # the same people again: answered from the log, no charge
    assert len(fake.pr.asked) == len(asked_once)
    check_people(fake)


def test_cap_per_pull(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("PROSPEO_MAX_CREDITS_PER_PULL", "5")
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=200, max_credits=400)
    finish(client, pid)
    assert prospeo.spent(pid) <= 5 + 50                   # one lookup call may end a little over
    assert db.q1("SELECT 1 x FROM contacts WHERE pull_id=? AND prospeo_state='skipped' AND prospeo_note LIKE "
                 "'%PROSPEO_MAX_CREDITS_PER_PULL%'", (pid,))
    check_books(fake)


def test_few_credits_left_means_not_asked(env, monkeypatch):
    client, fake, clock = env
    fake.pr.credits = 10
    on(client)
    prospeo.refresh_credits()
    no_seamless_emails(fake)
    pid = start(client, US, target=30, max_credits=200)
    finish(client, pid)
    assert fake.pr.charged == 0 and "fewer than 20" in prospeo.ready()[1]
    check_books(fake)


@pytest.mark.parametrize("modes", [["500"], ["timeout"], ["garbage"], ["500", "500", "500"]])
def test_errors_never_become_emails(env, modes):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    fake.pr.fail_next = list(modes)
    pid = start(client, US, target=40, max_credits=200)
    p = finish(client, pid, clock=clock)
    assert p["status"] == "done"
    check_books(fake)
    check_people(fake)


def test_rate_limit_is_a_wait_not_an_error(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    fake.pr.fail_next = ["429"]
    client.delete("/api/verifier")                       # guessing (LP_TEST_GUESSING=1) could fill the target alone
    pid = start(client, US, target=30, max_credits=200)
    p = finish(client, pid, clock=clock)
    assert p["prospeo"]["found"] > 0 and not db.q1("SELECT errors_in_row FROM prospeo")["errors_in_row"]
    check_books(fake)
    check_people(fake)


def test_out_of_credits_stops_cleanly(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    fake.pr.fail_next = ["no_credits"]
    pid = start(client, US, target=30, max_credits=200)
    p = finish(client, pid)
    assert p["status"] == "done" and prospeo.ready()[0] is False and "fewer than" in prospeo.ready()[1]
    check_books(fake)


def test_stop_means_no_more_prospeo(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=300, max_credits=600)
    for _ in range(3000):
        engine.tick()
        if fake.pr.asked:
            break
    client.post(f"/api/pulls/{pid}/stop")
    n = len(fake.pr.asked)
    run(client, pid)
    assert len(fake.pr.asked) == n
    check_books(fake)


def test_target_is_not_overshot(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=25, max_credits=200)
    p = finish(client, pid)
    assert p["stats"]["emails"] <= 25 + 50


# ================================================================ people search (company lists)
def test_people_search_fills_companies_seamless_had_nobody_at(env):
    client, fake, clock = env
    on(client)
    doms = short_list(fake)
    pid = start_list(client, doms, per_company=3, filters=dict(TITLES))
    p = finish(client, pid)
    found = db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL AND email_source='prospeo'", (pid,))
    assert found, "Prospeo's search added nobody"
    extra = {x["pid"] for x in fake.pr.extra}
    assert any(fake.mailboxes[c["email"]] in extra for c in found)        # people Seamless never had
    for c in found:
        assert any(t.lower() in (c["title"] or "").lower() for t in TITLES["jobTitle"]["in"])
        assert c["submitted_at"] is None
    by = collections.Counter(c["domain"] for c in db.q(f"SELECT domain FROM contacts WHERE pull_id=? AND "
                                                       f"{engine.DELIVERABLE}", (pid,)))
    assert max(by.values()) <= 3
    assert p["prospeo"]["search_people"] > 0 and p["prospeo"]["search_found"] > 0
    assert p["stats"]["pro_seen"] == p["prospeo"]["search_people"]
    assert ("Prospeo's search found" in (p.get("stop_reason") or "")) or p["stop_reason"].startswith("Reached your target")
    asked = {d for _, b in fake.searches for d in (b.get("companyDomain") or [])}
    assert set(doms) <= asked                                             # Seamless was asked first
    for b in fake.pr.searches:
        assert len(b["filters"]["company"]["websites"]["include"]) <= 50
    check_books(fake)
    check_people(fake)


def test_people_search_respects_countries_exclusions_and_memory(env):
    client, fake, clock = env
    on(client)
    doms = short_list(fake, 40)
    f = {"jobTitle": {"in": ["CEO", "COO", "Owner", "Intern"], "out": ["Intern"]},
         "contactCountry": {"in": ["United States"]}}
    pid = start_list(client, doms, per_company=3, filters=f)
    finish(client, pid)
    for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL", (pid,)):
        assert "intern" not in (c["title"] or "").lower() and c["country"] == "United States"
    pid2 = start_list(client, doms, per_company=3, filters=f)
    finish(client, pid2)
    one = {c["name"] + c["domain"] for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL", (pid,))}
    two = {c["name"] + c["domain"] for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL", (pid2,))}
    assert not one & two
    check_books(fake)
    check_people(fake)


def test_country_names_not_accepted_are_filtered_here(env):
    client, fake, clock = env
    on(client)
    fake.pr.location_invalid = True
    f = dict(TITLES, contactCountry={"in": ["United States"]})
    pid = start_list(client, short_list(fake, 40), per_company=3, filters=f)
    finish(client, pid)
    assert db.get_meta("prospeo_location_ok") is False
    assert db.q1("SELECT 1 x FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL", (pid,))
    for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_pid IS NOT NULL", (pid,)):
        assert c["country"] == "United States"
    check_books(fake)
    check_people(fake)


def test_search_switched_off_and_filter_pulls_never_search(env):
    client, fake, clock = env
    on(client)
    client.post("/api/prospeo", json={"search_on": False})
    pid = start_list(client, short_list(fake, 20), per_company=2, filters=dict(TITLES))
    finish(client, pid)
    assert not fake.pr.searches
    client.post("/api/prospeo", json={"search_on": True})
    pid2 = start(client, US, target=30, max_credits=200)
    finish(client, pid2)
    assert not fake.pr.searches                         # only company lists are searched
    check_books(fake)


def test_empty_pages_cost_nothing_and_pages_are_capped(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("PROSPEO_SEARCH_MAX_PAGES", "1")
    on(client)
    pid = start_list(client, short_list(fake, 60), per_company=3, filters=dict(TITLES))
    finish(client, pid)
    pages = collections.Counter(len(b["filters"]["company"]["websites"]["include"]) for b in fake.pr.searches)
    assert all(b.get("page") == 1 for b in fake.pr.searches)
    check_books(fake)


def test_stop_during_people_search(env):
    client, fake, clock = env
    on(client)
    pid = start_list(client, short_list(fake, 60), per_company=3, filters=dict(TITLES))
    for _ in range(4000):
        engine.tick()
        if fake.pr.searches:
            break
    client.post(f"/api/pulls/{pid}/stop")
    n = len(fake.pr.searches)
    p = run(client, pid)
    assert len(fake.pr.searches) == n and p["status"] == "done"
    check_books(fake)


def test_with_guessing_and_chaos(env):
    client, fake, clock = env
    add_verifier(client)
    on(client)
    fake.chaos_poll = True
    fake.pr.fail_next = ["500", "429", "timeout"]
    pid = start_list(client, short_list(fake, 60), per_company=2, filters=dict(TITLES))
    run(client, pid, ticks=20000, clock=clock)
    check_books(fake)
    check_people(fake)


def test_prospeo_before_icypeas_never_both_for_one_person(env):
    client, fake, clock = env
    on(client)
    add_icypeas(client)                                   # both switched on: Prospeo first, Icypeas after
    no_seamless_emails(fake)
    pid = start(client, US, target=120, max_credits=400)
    finish(client, pid)
    for _ in range(300):
        engine.tick()
    both = db.q("SELECT * FROM contacts WHERE pull_id=? AND prospeo_state='found' AND icy_state IS NOT NULL "
                "AND icy_state<>''", (pid,))
    assert not both
    for c in db.q("SELECT * FROM contacts WHERE pull_id=? AND icy_state='asked' OR (pull_id=? AND icy_state='found')",
                  (pid, pid)):
        assert c["prospeo_state"] not in (None, "", "retry")
    check_people(fake)


def test_download_says_prospeo(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=20, max_credits=200)
    finish(client, pid)
    txt = client.get(f"/api/pulls/{pid}/download?kind=anavmail&format=csv").text
    assert "prospeo" in txt and "before 2.5" not in txt


def test_people_table_and_page_show_prospeo(env):
    client, fake, clock = env
    on(client)
    no_seamless_emails(fake)
    pid = start(client, US, target=20, max_credits=200)
    finish(client, pid)
    r = client.get(f"/api/pulls/{pid}/people?view=emails&limit=50")
    rows = r.json().get("rows") or r.json().get("items")
    assert any(x.get("prospeo_note") for x in rows)
    page = client.get("/").text
    assert "drawProspeo" in page and "Search companies where Seamless had nobody" in page


def test_rate_limit_with_icypeas_on_keeps_people_for_prospeo(env):
    client, fake, clock = env
    on(client)
    add_icypeas(client)
    no_seamless_emails(fake)
    fake.pr.fail_next = ["429"]
    client.delete("/api/verifier")
    pid = start(client, US, target=40, max_credits=200)
    p = finish(client, pid, clock=clock)
    assert p["prospeo"]["found"] > 0
    both = db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND prospeo_state='found' AND "
                 "icy_state IN ('asked','found')", (pid,))["n"]
    assert both == 0
    check_books(fake)
    check_people(fake)


def test_old_prospeo_key_from_before_2_5_is_switched_off_not_used(env):
    client, fake, clock = env
    from app import main
    db.x("INSERT OR REPLACE INTO prospeo(id, api_key, enabled) VALUES (1, 'old-key-from-2-4', 1)")
    db.set_meta("icypeas_off_29", None)
    main._switch_icypeas_off_once()
    st = client.get("/api/prospeo").json()
    assert st["has_key"] and not st["enabled"] and "earlier version" in st["last_error"]
    no_seamless_emails(fake)
    calls = fake.pr.calls
    pid = start(client, US, target=20, max_credits=200)
    finish(client, pid)
    assert fake.pr.calls == calls
    db.x("UPDATE prospeo SET enabled=0 WHERE id=1")
    main._switch_icypeas_off_once()                       # only once: never switched off again after that
    st = client.post("/api/prospeo", json={"enabled": True}).json()
    assert st["enabled"] and not st["last_error"]
    main._switch_icypeas_off_once()
    assert client.get("/api/prospeo").json()["enabled"]
