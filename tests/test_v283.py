"""Lead Puller 2.8.3: Seamless is asked for the email only (1 credit a person), the real price is read from Seamless's
balance on every lookup, the first lookup on each account is a small test, and a pull pauses instead of paying more.

The fake Seamless charges like the real one: 1 credit per 50 search results; per person 1 for the email and 5 for the
phone, the phone when asked for or when the user's Contact Data is Full Contact (the default). Every test tries to make
the tool overspend, then checks the books against what the fake really charged, to the credit."""
import os

import pytest

from app import db, engine, seamless
from tests.conftest import US, add_account, check_books, check_people, run, start
from tests.test_v25_enrich import _csv, _people_rows, enrich


def research_calls(fake, key=None):
    return [b for k, b in fake.research_bodies if key is None or k == key]


def research_charged(fake, key=None):
    return sum(n for k, kind, n in fake.charges if kind == "research" and (key is None or k == key))


def people_sent(body):
    return len(body.get("searchResultIds") or body.get("contacts") or [])


def wait_answers(client, pid):
    """A paused pull still collects the answers for people already paid for."""
    for _ in range(300):
        if not db.q1("SELECT COUNT(*) n FROM research_requests WHERE resolved_at IS NULL")["n"]:
            return
        engine.tick()
    raise AssertionError("answers never came back")


# ---------------------------------------------------------------- the normal case: email only, 1 credit a person
def test_every_lookup_asks_for_the_email_only_and_costs_one_credit(env):
    client, fake, clock = env                       # the Seamless user is on Full Contact (the default)
    pid = start(client, US, target=120, max_credits=1000)
    p = run(client, pid)
    assert p["stats"]["emails"] >= 120
    calls = research_calls(fake)
    assert calls and all(b.get("researchTypes") == ["email"] for b in calls)
    sent = sum(people_sent(b) for b in calls)
    assert research_charged(fake) == sent                      # 1 a person, never the 6 of Full Contact
    assert p["stats"]["extra_credits"] == 0 and p["status"] == "done"
    assert p["stats"]["credits"] == p["stats"]["search_credits"] + p["stats"]["research_credits"]
    check_books(fake)
    check_people(fake)


def test_search_pages_are_counted_at_one_credit_per_50(env):
    client, fake, clock = env
    run(client, start(client, US, target=60, max_credits=500))
    for row in db.q("SELECT * FROM ledger WHERE kind='search'"):
        rows = int(row["note"].rsplit(",", 1)[1].split()[0])
        assert row["credits"] == -(-rows // 50), row
    check_books(fake)


def test_first_lookup_is_a_test_of_ten_then_full_batches(env):
    client, fake, clock = env
    run(client, start(client, US, target=150, max_credits=1000))
    sizes = [people_sent(b) for b in research_calls(fake)]
    assert sizes[0] <= 10, sizes
    if os.environ.get("LP_TEST_GUESSING") != "1":         # guessing makes the paid batches small anyway
        assert max(sizes) > 10, sizes
    # the next pull starts with a test again
    n = len(sizes)
    run(client, start(client, US, target=40, max_credits=500))
    assert people_sent(research_calls(fake)[n]) <= 10
    check_books(fake)
    check_people(fake)


def test_each_account_gets_its_own_test(env):
    client, fake, clock = env
    fake.pools["key-alpha-1111"] = 120               # runs low mid-pull; the second account takes over
    client.post(f"/api/accounts/{db.q1('SELECT id FROM accounts')['id']}/check")
    add_account(client, fake)
    run(client, start(client, US, target=200, max_credits=2000))
    b = research_calls(fake, "key-bravo-2222")
    # with guessing and Icypeas on, account A can be enough on its own (then B is never used, nothing to test)
    if os.environ.get("LP_TEST_GUESSING") != "1" and os.environ.get("LP_TEST_ICYPEAS") != "1":
        assert b
    assert not b or people_sent(b[0]) <= 10
    check_books(fake)
    check_people(fake)


# ---------------------------------------------------------------- trying to make it overspend
def test_full_contact_charge_pauses_after_the_ten_person_test(env, monkeypatch):
    """Seamless ignores researchTypes and charges Full Contact: the pull stops after the test, about 60 credits,
    not thousands."""
    client, fake, clock = env
    fake.ignore_research_types.add("key-alpha-1111")
    pid = start(client, US, target=500, max_credits=5000)
    p = run(client, pid, until=("paused",))
    assert p["pause_kind"] == "price" and "6.0 a person" in p["error"] and "Emails only" in p["error"]
    calls = research_calls(fake)
    assert len(calls) == 1 and people_sent(calls[0]) <= 10
    assert research_charged(fake) <= 60
    wait_answers(client, pid)
    p = client.get(f"/api/pulls/{pid}").json()
    assert p["stats"]["extra_credits"] == research_charged(fake) - people_sent(calls[0])   # shown as above price
    assert p["stats"]["research_credits"] == research_charged(fake)                       # the real cost
    for _ in range(50):
        engine.tick()                                # paused: nothing more is spent
    assert len(research_calls(fake)) == 1
    check_books(fake)
    check_people(fake)


def test_resume_tests_again_and_pauses_again_if_still_wrong(env):
    client, fake, clock = env
    fake.ignore_research_types.add("key-alpha-1111")
    pid = start(client, US, target=200, max_credits=5000)
    run(client, pid, until=("paused",))
    assert client.post(f"/api/pulls/{pid}/resume").status_code == 200
    p = run(client, pid, until=("paused",))
    assert p["pause_kind"] == "price"
    assert len(research_calls(fake)) == 2 and all(people_sent(b) <= 10 for b in research_calls(fake))
    # fixed in Seamless (now honours email only): Resume carries on at 1 a person
    fake.ignore_research_types.discard("key-alpha-1111")
    client.post(f"/api/pulls/{pid}/resume")
    p = run(client, pid)
    assert p["status"] == "done" and p["stats"]["emails"] >= 200
    calls = research_calls(fake)
    assert research_charged(fake) == 6 * sum(people_sent(b) for b in calls[:2]) + sum(people_sent(b) for b in calls[2:])
    check_books(fake)
    check_people(fake)


def test_email_only_switched_off_and_full_contact_user_is_caught(env, monkeypatch):
    """Even with SEAMLESS_EMAIL_ONLY=0 (old behaviour), a Full Contact user can't drain the account."""
    client, fake, clock = env
    monkeypatch.setenv("SEAMLESS_EMAIL_ONLY", "0")
    pid = start(client, US, target=300, max_credits=5000)
    p = run(client, pid, until=("paused",))
    assert p["pause_kind"] == "price"
    assert "researchTypes" not in research_calls(fake)[0]
    assert research_charged(fake) <= 60
    wait_answers(client, pid)
    check_books(fake)


def test_email_only_switched_off_and_user_set_to_emails_only_is_fine(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("SEAMLESS_EMAIL_ONLY", "0")
    fake.contact_data["key-alpha-1111"] = "email"
    p = run(client, start(client, US, target=100, max_credits=1000))
    assert p["status"] == "done" and p["stats"]["extra_credits"] == 0
    check_books(fake)


def test_price_change_mid_pull_is_caught_on_the_next_lookup(env):
    client, fake, clock = env
    pid = start(client, US, target=400, max_credits=5000)
    for _ in range(400):
        engine.tick()
        if len(research_calls(fake)) >= 3:
            break
    assert len(research_calls(fake)) >= 3
    before = research_charged(fake)
    n_calls = len(research_calls(fake))
    fake.ignore_research_types.add("key-alpha-1111")
    p = run(client, pid, until=("paused", "done"))
    assert p["status"] == "paused" and p["pause_kind"] == "price"
    after_calls = research_calls(fake)[n_calls:]
    assert len(after_calls) == 1                                       # one lookup at the wrong price, then stop
    assert research_charged(fake) - before == 6 * people_sent(after_calls[0])
    wait_answers(client, pid)
    check_books(fake)
    check_people(fake)


def test_max_credits_counts_what_seamless_really_took(env):
    client, fake, clock = env
    fake.ignore_research_types.add("key-alpha-1111")
    pid = start(client, US, target=500, max_credits=5000)
    run(client, pid, until=("paused",))
    wait_answers(client, pid)
    assert db.pull_spend(pid) == fake.charged_by_key["key-alpha-1111"]
    assert db.month_spend() == fake.charged_by_key["key-alpha-1111"]


@pytest.mark.parametrize("code", ["fullContactRequired", "component-disabled-for-org", "variable-credits-disabled"])
def test_seamless_refusing_email_only_pauses_and_charges_nothing(env, code):
    client, fake, clock = env
    fake.refuse_email_only["key-alpha-1111"] = code
    pid = start(client, US, target=200, max_credits=2000)
    p = run(client, pid, until=("paused",))
    assert p["pause_kind"] == "price" and "Nothing was charged" in p["error"] and "Emails only" in p["error"]
    assert research_charged(fake) == 0
    a = db.q1("SELECT * FROM accounts")
    assert not a["last_error"] and a["enabled"]                      # the key itself is fine
    assert not db.q1("SELECT COUNT(*) n FROM contacts WHERE skip_kind='expired'")["n"]    # nobody thrown away
    for _ in range(30):
        engine.tick()
    assert research_charged(fake) == 0
    del fake.refuse_email_only["key-alpha-1111"]
    client.post(f"/api/pulls/{pid}/resume")
    p = run(client, pid)
    assert p["status"] == "done" and p["stats"]["emails"] >= 200
    check_books(fake)
    check_people(fake)


def test_researchtypes_not_understood_pauses_instead_of_skipping_people(env, monkeypatch):
    """A 400 about researchTypes must not be read as 'Seamless no longer knows these people'."""
    client, fake, clock = env
    orig = fake.research

    def research(request):
        import json as _j
        body = _j.loads(request.content)
        if body.get("researchTypes"):
            return fake._resp(400, {"code": "invalidArguments", "message": "researchTypes: unknown field"})
        return orig(request)
    monkeypatch.setattr(fake, "research", research)
    pid = start(client, US, target=100, max_credits=1000)
    p = run(client, pid, until=("paused",))
    assert p["pause_kind"] == "price"
    assert not db.q1("SELECT COUNT(*) n FROM contacts WHERE skip_kind='expired'")["n"]
    assert research_charged(fake) == 0


def test_someone_else_using_the_same_seamless_user_a_little_is_no_false_alarm(env):
    client, fake, clock = env
    fake.extra_spend["key-alpha-1111"] = 2           # e.g. AnavMail's Moved on lookup at that moment
    p = run(client, start(client, US, target=80, max_credits=1000))
    assert p["status"] == "done"


def test_enrichment_lookups_are_email_only_and_guarded(env):
    client, fake, clock = env
    rows, ps = _people_rows(fake, 40)
    chk, pid = enrich(client, _csv(rows))
    p = run(client, pid)
    calls = research_calls(fake)
    assert calls and all(b.get("researchTypes") == ["email"] for b in calls)
    assert people_sent(calls[0]) <= 10
    check_books(fake)
    # and a Full Contact charge on an enrichment pauses it too
    fake.ignore_research_types.add("key-alpha-1111")
    rows2, _ = _people_rows(fake, 40, start_at=40)
    chk, pid2 = enrich(client, _csv(rows2))
    p2 = run(client, pid2, until=("paused", "done"))
    assert p2["status"] == "paused" and p2["pause_kind"] == "price"
    wait_answers(client, pid2)
    check_books(fake)


def test_price_check_off_still_asks_for_email_only(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("SEAMLESS_PRICE_CHECK", "0")
    run(client, start(client, US, target=60, max_credits=500))
    assert all(b.get("researchTypes") == ["email"] for b in research_calls(fake))
    check_books(fake)


def test_test_batch_off(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("SEAMLESS_TEST_BATCH", "0")
    run(client, start(client, US, target=150, max_credits=1000))
    if os.environ.get("LP_TEST_GUESSING") != "1":
        assert people_sent(research_calls(fake)[0]) > 10
    check_books(fake)


def test_research_error_after_charging_still_counted_once(env):
    """The 'Seamless didn't answer' path still uses the balance read right before the lookup."""
    client, fake, clock = env
    pid = start(client, US, target=120, max_credits=1000)
    for _ in range(200):
        engine.tick()
        if len(research_calls(fake)) >= 2:
            break
    fake.research_fail_next = "500_after_charge"
    p = run(client, pid, until=("done", "paused"))
    if p["status"] == "paused":
        client.post(f"/api/pulls/{pid}/resume")
        p = run(client, pid)
    check_books(fake)
    check_people(fake)


def test_version_and_settings_page(env):
    client, fake, clock = env
    r = client.get("/api/settings").json()
    assert r["version"].startswith("2.8.")
    assert "Seamless charges" in str(r["groups"]) and "SEAMLESS_TEST_BATCH" in str(r["groups"])


def test_no_crash_logged_when_a_pull_pauses_on_price(env, caplog):
    client, fake, clock = env
    fake.ignore_research_types.add("key-alpha-1111")
    pid = start(client, US, target=200, max_credits=2000)
    run(client, pid, until=("paused",))
    assert "step failed" not in caplog.text


def test_two_pulls_at_once_on_one_account_no_false_alarm(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("MAX_PULLS_AT_ONCE", "2")
    a = start(client, US, target=120, max_credits=1000)
    b = start(client, {"contactCountry": {"in": ["Canada", "Israel"]}}, target=40, max_credits=500)
    for _ in range(3000):
        engine.tick()
        sa, sb = (client.get(f"/api/pulls/{x}").json() for x in (a, b))
        if sa["status"] in ("done", "paused") and sb["status"] in ("done", "paused"):
            break
    assert sa["status"] == "done" and sb["status"] == "done", (sa.get("error"), sb.get("error"))
    assert sa["stats"]["extra_credits"] == 0 and sb["stats"]["extra_credits"] == 0
    check_books(fake)
    check_people(fake)


def test_no_balance_in_seamless_answer_is_no_false_alarm(env, monkeypatch):
    client, fake, clock = env
    orig = fake.research

    def research(request):
        r = orig(request)
        r.headers.pop("X-PublicAPI-Credits", None)
        return r
    monkeypatch.setattr(fake, "research", research)
    p = run(client, start(client, US, target=80, max_credits=1000))
    assert p["status"] == "done" and p["stats"]["extra_credits"] == 0
    check_books(fake)


def test_a_big_outside_spend_during_the_test_pauses_with_the_reason(env):
    """If someone spends a lot on the same Seamless user at that very moment, the pull can't tell it apart from a
    wrong price, so it pauses and says what it saw (Resume carries on)."""
    client, fake, clock = env
    fake.extra_spend["key-alpha-1111"] = 40
    pid = start(client, US, target=80, max_credits=1000)
    p = run(client, pid, until=("paused", "done"))
    assert p["status"] == "paused" and p["pause_kind"] == "price"
    client.post(f"/api/pulls/{pid}/resume")
    p = run(client, pid)
    assert p["status"] == "done"
