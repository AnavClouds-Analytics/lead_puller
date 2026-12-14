"""2.8.5: guessing spends far fewer MillionVerifier checks by default. Trying common formats at companies whose format
isn't known yet (GUESS_PROBE) is off, and guessing stops while MillionVerifier still has 5,000 checks left
(GUESS_MIN_CHECKS_LEFT), so it can never use up the checks AnavMail needs for every new lead (same key).
Both stay .env settings: GUESS_PROBE=1 / GUESS_MIN_CHECKS_LEFT=200 bring back 2.8.4's behaviour."""
from app.config import APP_VERSION, cfg
from tests.conftest import add_verifier, check_books, check_people, run
from tests.test_guessing import company_domains, start_list


def defaults(monkeypatch):
    for k in ("GUESS_PROBE", "GUESS_MIN_CHECKS_LEFT"):
        monkeypatch.delenv(k, raising=False)


def test_new_defaults(env, monkeypatch):
    defaults(monkeypatch)
    assert cfg.GUESS_PROBE is False and cfg.GUESS_MIN_CHECKS_LEFT == 5000
    client, fake, clock = env
    flat = {r["key"]: r["value"] for g in client.get("/api/settings").json()["groups"] for r in g["rows"]}
    assert flat["GUESS_PROBE"] == "0" and flat["GUESS_MIN_CHECKS_LEFT"] == "5000"
    assert APP_VERSION >= "2.8.5"


def test_env_still_wins(env, monkeypatch):
    monkeypatch.setenv("GUESS_PROBE", "1")
    monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "200")
    assert cfg.GUESS_PROBE is True and cfg.GUESS_MIN_CHECKS_LEFT == 200


def test_no_checks_below_the_5000_reserve(env, monkeypatch):
    defaults(monkeypatch)
    client, fake, clock = env
    fake.mv.credits = 4999
    add_verifier(client)
    pid = start_list(client, company_domains(fake, 20))
    p = run(client, pid)
    assert fake.mv.checks == [] and p["status"] == "done"      # paid in Seamless as usual, not a single check spent
    check_books(fake)
    check_people(fake)


def test_fewer_checks_than_with_probing_and_same_people(env, monkeypatch, tmp_path):
    """Same company list, with and without probing: without it MillionVerifier is only asked for people at companies
    whose format is already known from real emails, so it is never asked more often, and nobody is paid for twice."""
    from tests.test_v22 import fresh
    client, fake0, clock = env
    doms = company_domains(fake0, 40, min_people=2)
    res = {}
    for name, probe in (("probe", "1"), ("default", None)):
        defaults(monkeypatch)
        if probe:
            monkeypatch.setenv("GUESS_PROBE", probe)
        monkeypatch.setenv("GUESS_MIN_CHECKS_LEFT", "200")
        fake = fresh(client, monkeypatch, tmp_path, name)
        pid = start_list(client, doms, per_company=2)
        p = run(client, pid)
        res[name] = {"checks": len(fake.mv.checks), "emails": p["stats"]["emails"], "status": p["status"]}
        check_books(fake)
        check_people(fake)
    print("\nwith probing vs 2.8.5 default:", res)
    assert res["default"]["checks"] < res["probe"]["checks"], res
    assert res["default"]["status"] == "done", res
