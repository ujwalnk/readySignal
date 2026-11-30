"""Inbound limit webhook: POST /hooks/limit sets an account's cooldown to the next occurrence of a clock time."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.engine import ConfigError, Engine, ValidationFailed, next_occurrence, parse_clock_time
from app.main import create_app

from conftest import SECRET, new_account, run

PAYLOAD = {"app": "Claude (nk.ujwal)", "reset": "3:20 PM", "event": "session_over", "window": "Claude"}


@pytest.fixture
def hook(data_dir, clock, monkeypatch):
    monkeypatch.delenv("READY_SIGNAL_HOOK_TOKEN", raising=False)
    monkeypatch.delenv("READY_SIGNAL_TIMEZONE", raising=False)
    with TestClient(create_app(str(data_dir), SECRET, start_scheduler=False, clock=clock)) as c:
        run(c.app.state.engine.update_settings({"timezone": "Asia/Kolkata"}))  # 08:00 UTC == 13:30 IST
        yield c


def eng(c):
    return c.app.state.engine


def timer(c, a):
    return eng(c).state["timers"][a["id"]]


def test_parse_clock_time_accepts_common_formats():
    assert parse_clock_time("3:20 PM") == (15, 20)
    assert parse_clock_time("3:20pm") == (15, 20)
    assert parse_clock_time("3 PM") == (15, 0)
    assert parse_clock_time("12:05 AM") == (0, 5)
    assert parse_clock_time("12:05 PM") == (12, 5)
    assert parse_clock_time("15:20") == (15, 20)
    assert parse_clock_time(" 9:00 a.m. ") == (9, 0)
    for bad in ("", "noon", "13:00 PM", "0:30 AM", "3:75 PM", "25:00", "3:20 PM extra"):
        with pytest.raises(ValidationFailed):
            parse_clock_time(bad)


def test_next_occurrence_today_tomorrow_and_dst():
    utc = timezone.utc
    now = datetime(2026, 10, 15, 8, 0, tzinfo=utc)  # 13:30 in Kolkata
    assert next_occurrence(15, 20, "Asia/Kolkata", now) == datetime(2026, 10, 15, 9, 50, tzinfo=utc)
    assert next_occurrence(13, 0, "Asia/Kolkata", now) == datetime(2026, 10, 16, 7, 30, tzinfo=utc)  # passed -> tomorrow
    assert next_occurrence(13, 30, "Asia/Kolkata", now) == datetime(2026, 10, 16, 8, 0, tzinfo=utc)  # == now -> tomorrow
    # 02:30 does not exist in New York on 2026-03-08: skip to the next day
    gap = datetime(2026, 3, 8, 3, 0, tzinfo=utc)
    assert next_occurrence(2, 30, "America/New_York", gap) == datetime(2026, 3, 9, 6, 30, tzinfo=utc)
    # 01:30 occurs twice on 2026-11-01: the earlier (EDT) one
    assert next_occurrence(1, 30, "America/New_York", datetime(2026, 11, 1, 0, 0, tzinfo=utc)) == datetime(
        2026, 11, 1, 5, 30, tzinfo=utc
    )


def test_starts_a_cooldown_ending_at_the_next_occurrence(hook, clock):
    a = new_account(eng(hook), "Claude (nk.ujwal)")
    r = hook.post("/hooks/limit", json=PAYLOAD)  # no CSRF header needed
    assert r.status_code == 200, r.text
    assert r.json() == {
        "account": "Claude (nk.ujwal)",
        "action": "started",
        "status": "cooling",
        "reset_at": "2026-10-15T09:50:00Z",
        "window": "Claude",
    }
    t = timer(hook, a)
    assert t["status"] == "cooling" and t["ts_expired"] == "2026-10-15T09:50:00Z" and t["reset_count"] == 1
    assert eng(hook).accounts["accounts"][0]["duration_seconds"] == 3600  # default duration untouched


def test_time_already_passed_means_tomorrow(hook, clock):
    new_account(eng(hook), "Claude (nk.ujwal)")
    clock.advance(hours=3)  # 11:00 UTC == 16:30 IST, after 3:20 PM
    assert hook.post("/hooks/limit", json=PAYLOAD).json()["reset_at"] == "2026-10-16T09:50:00Z"


def test_name_is_searched_case_insensitively_and_by_substring(hook):
    a = new_account(eng(hook), "Claude (nk.ujwal)")
    new_account(eng(hook), "ChatGPT")
    r = hook.post("/hooks/limit", json={**PAYLOAD, "app": "  nk.UJWAL "})
    assert r.status_code == 200 and r.json()["account"] == "Claude (nk.ujwal)"
    assert timer(hook, a)["status"] == "cooling"


def test_exact_name_wins_over_longer_matches(hook):
    new_account(eng(hook), "Claude")
    b = new_account(eng(hook), "Claude (nk.ujwal)")
    assert hook.post("/hooks/limit", json={**PAYLOAD, "app": "claude (nk.ujwal)"}).status_code == 200
    assert timer(hook, b)["status"] == "cooling"
    assert hook.post("/hooks/limit", json={**PAYLOAD, "app": "Claude"}).json()["account"] == "Claude"


def test_running_cooldown_is_moved_without_counting_a_reset(hook, clock):
    a = new_account(eng(hook), "Claude (nk.ujwal)")
    run(eng(hook).start(a["id"]))
    before = dict(timer(hook, a))
    r = hook.post("/hooks/limit", json=PAYLOAD)
    assert r.json()["action"] == "moved" and r.json()["reset_at"] == "2026-10-15T09:50:00Z"
    t = timer(hook, a)
    assert t["ts_expired"] == "2026-10-15T09:50:00Z" and t["expiry_id"] != before["expiry_id"]
    assert t["ts_start"] == before["ts_start"] and t["reset_count"] == before["reset_count"]
    again = hook.post("/hooks/limit", json=PAYLOAD).json()  # same target -> nothing changes
    assert again["action"] == "unchanged" and timer(hook, a)["expiry_id"] == t["expiry_id"]


def test_expired_timer_is_settled_then_restarted(hook, clock):
    a = new_account(eng(hook), "Claude (nk.ujwal)")
    run(eng(hook).start(a["id"]))
    clock.advance(hours=2)  # the 1 h cooldown lapsed unnoticed
    r = hook.post("/hooks/limit", json=PAYLOAD)
    assert r.json()["action"] == "started" and timer(hook, a)["reset_count"] == 2


def test_errors(hook):
    new_account(eng(hook), "Claude (nk.ujwal)")
    new_account(eng(hook), "Claude (work)")
    archived = new_account(eng(hook), "Old Tool")
    run(eng(hook).set_archived(archived["id"], True))
    post = lambda **kw: hook.post("/hooks/limit", json={**PAYLOAD, **kw})  # noqa: E731
    assert post(app="Gemini").status_code == 404
    assert post(app="Old Tool").status_code == 404  # archived accounts are not matched
    assert post(app="Claude").status_code == 409  # matches two accounts, neither exactly
    assert post(app="   ").status_code == 422
    assert post(reset="soon").status_code == 422
    assert post(event="session_started").status_code == 422
    assert hook.post("/hooks/limit", json={"app": "Claude (nk.ujwal)"}).status_code == 422  # reset is required
    assert hook.post("/hooks/limit", content=b"nope").status_code == 422
    assert all(t["status"] != "cooling" for t in eng(hook).state["timers"].values())  # nothing changed


def test_completion_notifies_like_any_cooldown(hook, clock, curl):
    from conftest import setup_slack

    run(setup_slack(eng(hook)))
    a = new_account(eng(hook), "Claude (nk.ujwal)")
    hook.post("/hooks/limit", json=PAYLOAD)
    clock.advance(hours=2)  # past 09:50 UTC
    run(eng(hook).process_due())
    run(eng(hook).deliver_due())
    assert curl.calls and b"Claude (nk.ujwal)" in curl.calls[0]["body"]
    assert timer(hook, a)["status"] == "available"


# ------------------------------------------------------------------ optional token
def token_client(data_dir, clock, monkeypatch, token):
    monkeypatch.setenv("READY_SIGNAL_HOOK_TOKEN", token)
    return TestClient(create_app(str(data_dir), SECRET, start_scheduler=False, clock=clock))


def test_token_is_required_when_configured(data_dir, clock, monkeypatch):
    token = "x" * 24
    with token_client(data_dir, clock, monkeypatch, token) as c:
        new_account(eng(c), "Claude (nk.ujwal)")
        assert c.post("/hooks/limit", json=PAYLOAD).status_code == 401
        assert c.post("/hooks/limit", json=PAYLOAD, headers={"X-Webhook-Token": "y" * 24}).status_code == 401
        assert c.post("/hooks/limit", json=PAYLOAD, headers={"Authorization": "Bearer nope"}).status_code == 401
        assert c.post("/hooks/limit", json=PAYLOAD, headers={"X-Webhook-Token": ("é" * 12).encode()}).status_code == 401
        assert c.post("/hooks/limit", json=PAYLOAD, headers={"X-Webhook-Token": token}).status_code == 200
        assert c.post("/hooks/limit", json=PAYLOAD, headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_short_token_refuses_to_start_without_echoing_it(data_dir, clock, monkeypatch):
    monkeypatch.setenv("READY_SIGNAL_HOOK_TOKEN", "short-secret")
    with pytest.raises(ConfigError) as exc:
        Engine(data_dir, SECRET, clock).load()
    assert "short-secret" not in str(exc.value)
