"""2.8.4: MillionVerifier's balance is read from all its credit types, a check's own number never overwrites it, and
a pull waits for a paused MillionVerifier instead of paying Seamless for people a free guess could find."""
import pytest

from app import db, engine, verifier
from tests.conftest import add_verifier, check_books, check_people, run
from tests.test_guessing import company_domains, first_last_company, research_credits, start_list


def sidebar(client):
    return client.get("/api/meta").json()["overview"]["verifier"]


def seamless_people(fake):
    return sum(sum(d.values()) for d in fake.researched.values())


# ---------------------------------------------------------------- the balance
def test_gs_account_credits_in_bulk_show_the_real_balance(env):
    """G's case: MillionVerifier says credits=1 (and every check says 1) but 50,000 sit in bulk_credits."""
    client, fake, clock = env
    fake.mv.bucket_mode, fake.mv.small, fake.mv.credits = "bulk", 1, 50_000
    st = add_verifier(client)
    assert st["credits"] == 50_000
    assert st["credit_types"] == {"credits": 1, "bulk_credits": 50_000, "renewing_credits": 0}
    assert sidebar(client)["credits"] == 50_000
    assert verifier.ready() == (True, None)


def test_gs_account_keeps_guessing_through_a_whole_pull(env):
    """Before 2.8.4 the first check's "credits": 1 replaced the balance, guessing stopped (below 200) and every
    later person was paid for in Seamless. Now guessing carries on and the balance stays right."""
    client, fake, clock = env
    fake.mv.bucket_mode, fake.mv.small, fake.mv.credits = "bulk", 1, 50_000
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 40, min_people=3), per_company=3)
    p = run(client, pid, clock=clock)
    assert p["status"] == "done"
    assert len(fake.mv.checks) > 20
    assert p["guessing"]["guessed"] > 10, p["guessing"]
    st = verifier.status()
    assert st["credits"] >= 50_000 - len(fake.mv.checks) - 5 and st["credits"] > 1000
    assert verifier.ready()[0]
    check_books(fake)
    check_people(fake)


_SPEND = {}


@pytest.mark.parametrize("mode", ["plain", "bulk", "total"])
def test_same_pull_spends_the_same_seamless_whatever_the_credit_type(env, mode):
    """The money test: G's bulk-credits account must cost exactly as little Seamless as a plain account."""
    client, fake, clock = env
    fake.mv.bucket_mode, fake.mv.credits = mode, 50_000
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 30, min_people=3), per_company=3)
    p = run(client, pid, clock=clock)
    assert p["status"] == "done"
    _SPEND[mode] = (research_credits(pid), len(fake.mv.checks), p["guessing"]["guessed"])
    check_books(fake)
    check_people(fake)
    if len(_SPEND) == 3:
        # same Seamless spend and same guesses; checks can differ by one or two (parallel checks finish in any order)
        assert _SPEND["plain"][0] == _SPEND["bulk"][0] == _SPEND["total"][0], _SPEND
        assert _SPEND["plain"][2] == _SPEND["bulk"][2] == _SPEND["total"][2], _SPEND
        assert abs(_SPEND["plain"][1] - _SPEND["bulk"][1]) <= 3, _SPEND
        assert _SPEND["bulk"][2] > 5


def test_credits_and_bulk_showing_the_same_total_are_not_added_twice(env):
    client, fake, clock = env
    fake.mv.bucket_mode, fake.mv.credits = "total", 12_345
    assert add_verifier(client)["credits"] == 12_345


def test_renewing_credits_count_too(env):
    client, fake, clock = env
    fake.mv.balance_body = lambda: {"credits": 0, "bulk_credits": 300, "renewing_credits": 9_700, "plan": 2}
    assert add_verifier(client)["credits"] == 10_000


@pytest.mark.parametrize("body", [{"credits": None, "bulk_credits": "abc", "renewing_credits": -5},
                                  {"credits": "17.0", "bulk_credits": 3.9}, {"credits": 0}])
def test_odd_balance_answers_never_crash_or_go_negative(env, body):
    client, fake, clock = env
    fake.mv.balance_body = lambda: dict(body)
    st = add_verifier(client)
    assert st["credits"] >= 0
    assert st["credits"] == verifier.usable(body)[0]


def test_a_checks_own_number_never_replaces_the_balance(env):
    client, fake, clock = env
    fake.mv.bucket_mode, fake.mv.credits = "bulk", 50_000
    add_verifier(client)
    mailbox = next(iter(fake.mailboxes))
    assert verifier.check(mailbox) == "ok"
    assert verifier.status()["credits"] == 49_999                 # counted off; not set to the check's "1"
    assert db.q1("SELECT credits_after FROM verify_log ORDER BY id DESC")["credits_after"] == 1


def test_catch_all_and_unknown_are_not_counted_off(env):
    client, fake, clock = env
    add_verifier(client)
    before = verifier.status()["credits"]
    dom = next(d for d in (f"acme{i}.com" for i in range(300)) if d.endswith(".com") and
               __import__("tests.fakes", fromlist=["x"]).is_catch_all(d))
    assert verifier.check(f"nobody@{dom}") == "catch_all"
    assert verifier.status()["credits"] == before


# ---------------------------------------------------------------- re-reading the real balance
def test_balance_is_re_read_every_few_minutes_not_every_check(env):
    client, fake, clock = env
    add_verifier(client)
    calls = fake.mv.credit_calls
    for _ in range(30):
        verifier.maybe_refresh()
        clock.t += 5
    assert fake.mv.credit_calls == calls                        # 150 s < 5 minutes: no call
    clock.t += 300
    assert verifier.maybe_refresh() is True
    assert fake.mv.credit_calls == calls + 1


def test_a_low_looking_balance_is_re_read_within_a_minute(env):
    client, fake, clock = env
    fake.mv.credits = 150
    add_verifier(client)
    assert not verifier.ready()[0]
    fake.mv.credits = 20_000                                     # topped up
    clock.t += 61
    verifier.maybe_refresh()
    assert verifier.ready()[0]


def test_a_refresh_that_fails_keeps_the_last_balance(env):
    client, fake, clock = env
    add_verifier(client)
    fake.mv.balance_body = lambda: {"error": "down"}
    clock.t += 400
    assert verifier.maybe_refresh() is False
    assert verifier.status()["credits"] == 50_000


def test_refreshes_from_many_threads_make_one_call(env):
    import threading
    client, fake, clock = env
    add_verifier(client)
    clock.t += 400
    calls = fake.mv.credit_calls
    ts = [threading.Thread(target=verifier.maybe_refresh) for _ in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert 1 <= fake.mv.credit_calls - calls <= 2


def test_check_balance_button_shows_all_types(env):
    client, fake, clock = env
    add_verifier(client)
    fake.mv.bucket_mode, fake.mv.credits = "bulk", 61_000
    r = client.post("/api/verifier", json={"check": 1}).json()
    assert r["credits"] == 61_000 and r["credit_types"]["bulk_credits"] == 61_000


# ---------------------------------------------------------------- MillionVerifier really out of credits
def test_really_out_of_credits_stops_guessing_and_doesnt_flip_back_on(env, monkeypatch):
    """Checks may only use 'credits' (here 3) though bulk shows 50,000: after the refusal guessing stays off - the
    big number can't switch it back on again and again (each refusal = one person paid in Seamless)."""
    client, fake, clock = env
    monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "0")
    fake.mv.bucket_mode, fake.mv.small, fake.mv.credits = "api_small", 3, 50_000
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 40, min_people=3), per_company=3)
    p = run(client, pid, clock=clock)
    assert p["status"] == "done"
    assert len(fake.mv.checks) == 3
    # refused only by the checks already running side by side when the first refusal came back
    from app.config import cfg
    first = fake.mv.refused
    assert 1 <= first <= max(1, cfg.GUESS_PARALLEL)
    st = verifier.status()
    assert st["pause_reason"] == "credits" and not verifier.ready()[0]
    check_books(fake)
    check_people(fake)
    # Hours later the big bulk number still doesn't switch guessing back on
    clock.t += 2 * 3600
    pid = start_list(client, company_domains(fake, 80, min_people=2)[40:], per_company=2, name="later")
    run(client, pid, clock=clock)
    assert fake.mv.refused == first
    check_books(fake)
    check_people(fake)


def test_after_a_top_up_guessing_comes_back(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "0")
    fake.mv.credits = 1
    add_verifier(client)
    m = list(fake.mailboxes)
    verifier.check(m[0])
    assert verifier.check(m[1]) == "error"
    assert not verifier.ready()[0]
    clock.t += 120
    verifier.maybe_refresh()
    assert not verifier.ready()[0]                               # no top-up: still off
    fake.mv.credits = 10_000
    clock.t += 120
    verifier.maybe_refresh()
    assert verifier.ready() == (True, None)


def test_turning_guessing_back_on_clears_a_credits_pause(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "0")
    fake.mv.credits = 0
    add_verifier(client)
    verifier.check(next(iter(fake.mailboxes)))
    assert verifier.status()["pause_reason"] == "credits"
    client.post("/api/verifier", json={"enabled": False})
    client.post("/api/verifier", json={"enabled": True})
    assert verifier.status()["paused_until"] == 0


# ---------------------------------------------------------------- waiting for a paused MillionVerifier
def _errors_then_ok(fake, n=3):
    fake.mv.fail_next = ["error"] * n


def test_pull_waits_for_millionverifier_instead_of_paying_seamless(env):
    client, fake, clock = env
    doms = company_domains(fake, 30, min_people=3)
    add_verifier(client)
    pid = start_list(client, doms, per_company=3)
    # Let the pull learn some formats first, then break MillionVerifier for one pause.
    for _ in range(400):
        engine.tick()
        clock.t += 1
        if db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND email_source='guessed'", (pid,))["n"] >= 3:
            break
    _errors_then_ok(fake, 3)
    paid_before = seamless_people(fake)
    waited = 0
    for _ in range(20_000):
        p = client.get(f"/api/pulls/{pid}").json()
        if p["status"] == "done":
            break
        r = verifier._row()
        if (r["paused_until"] or 0) > clock() and (p.get("error") or "").startswith(engine.MV_WAIT_NOTE):
            waited += 1
            mid = seamless_people(fake)
            engine.tick()
            # while it waits, nobody new is sent to Seamless research
            assert seamless_people(fake) == mid
        else:
            engine.tick()
        clock.t += 1
    assert p["status"] == "done", p
    assert waited > 0
    assert seamless_people(fake) >= paid_before
    assert not (p.get("error") or "").startswith(engine.MV_WAIT_NOTE)
    assert p["guessing"]["guessed"] > 3
    check_books(fake)
    check_people(fake)


def test_waiting_has_a_limit_then_seamless_is_paid_as_usual(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("GUESS_WAIT_FOR_VERIFIER_MINUTES", "10")
    add_verifier(client)
    fake.mv.fail_next = ["error"] * 10_000                          # broken for good
    pid = start_list(client, company_domains(fake, 20, min_people=3), per_company=3)
    p = run(client, pid, clock=clock, ticks=40_000)
    assert p["status"] == "done"
    assert p["guessing"]["guessed"] == 0
    check_books(fake)
    check_people(fake)


def test_zero_means_never_wait(env, monkeypatch):
    client, fake, clock = env
    monkeypatch.setenv("GUESS_WAIT_FOR_VERIFIER_MINUTES", "0")
    add_verifier(client)
    fake.mv.fail_next = ["error"] * 10_000
    pid = start_list(client, company_domains(fake, 20, min_people=3), per_company=3)
    p = run(client, pid)                                              # no clock: it must not wait at all
    assert p["status"] == "done"


def test_stop_works_while_waiting(env):
    client, fake, clock = env
    add_verifier(client)
    fake.mv.fail_next = ["error"] * 10_000
    pid = start_list(client, company_domains(fake, 20, min_people=3), per_company=3)
    for _ in range(3000):
        engine.tick()
        p = client.get(f"/api/pulls/{pid}").json()
        if (p.get("error") or "").startswith(engine.MV_WAIT_NOTE):
            break
    assert (p.get("error") or "").startswith(engine.MV_WAIT_NOTE)
    paid = seamless_people(fake)
    assert client.post(f"/api/pulls/{pid}/stop").status_code == 200
    p = run(client, pid, until=("done", "stopped"), ticks=200)
    assert seamless_people(fake) == paid
    check_books(fake)


def test_no_waiting_when_nobody_could_be_guessed(env):
    """Guessing switched off on the Accounts page, or MillionVerifier out of credits: never wait."""
    client, fake, clock = env
    add_verifier(client)
    client.post("/api/verifier", json={"enabled": False})
    db.x("UPDATE verifier SET paused_until=?, pause_reason='errors' WHERE id=1", (clock() + 3600,))
    pid = start_list(client, company_domains(fake, 10, min_people=3), per_company=3)
    p = run(client, pid)
    assert p["status"] == "done"


def test_waiting_note_is_cleared_when_millionverifier_is_back(env):
    client, fake, clock = env
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 20, min_people=3), per_company=3)
    for _ in range(300):
        engine.tick()
        clock.t += 1
        if db.q1("SELECT COUNT(*) n FROM contacts WHERE pull_id=? AND state='kept'", (pid,))["n"]:
            break
    db.x("UPDATE verifier SET paused_until=?, pause_reason='errors' WHERE id=1", (clock() + 120,))
    engine.tick()
    assert client.get(f"/api/pulls/{pid}").json()["error"].startswith(engine.MV_WAIT_NOTE)
    clock.t += 200
    p = run(client, pid, clock=clock)
    assert p["status"] == "done"
    assert not (p.get("error") or "").startswith(engine.MV_WAIT_NOTE)


def test_new_settings_have_defaults():
    from app.config import cfg
    assert cfg.VERIFIER_REFRESH_MINUTES == 5
    assert cfg.GUESS_WAIT_FOR_VERIFIER_MINUTES == 30
    _ = first_last_company


def test_version_and_settings(env):
    client, fake, clock = env
    r = client.get("/api/settings").json()
    assert r["version"].startswith("2.8")
    assert "GUESS_WAIT_FOR_VERIFIER_MINUTES" in str(r["groups"]) and "VERIFIER_REFRESH_MINUTES" in str(r["groups"])


def test_parallel_refusals_and_errors_keep_the_out_of_credits_pause(env, monkeypatch):
    """Many checks running side by side all get "no credits" (plus some plain errors): it must stay an
    out-of-credits pause, never turn into an errors pause (a pull would then wait for nothing)."""
    import threading
    client, fake, clock = env
    monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "0")
    add_verifier(client)
    fake.mv.credits = 0
    # two plain errors (one short of an errors pause on their own) mixed in with the refusals, in any order
    fake.mv.fail_next = ["error", "500"]
    boxes = list(fake.mailboxes)[:20]
    ts = [threading.Thread(target=verifier.check, args=(b,)) for b in boxes]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    st = verifier.status()
    assert st["pause_reason"] == "credits", st
    assert engine._wait_for_verifier is not None
    pid = start_list(client, company_domains(fake, 10, min_people=3), per_company=3)
    p = run(client, pid)                                    # no clock: must not wait for MillionVerifier
    assert p["status"] == "done"
