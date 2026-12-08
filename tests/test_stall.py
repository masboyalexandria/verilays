import datetime

import pytest
from click.testing import CliRunner

from tests.conftest import DSN
from tests.test_webhook import webhook  # noqa: F401  (fixture)
from tests.test_worker import SECOND, book_tool, late_deadline, only_row
from verilays import stall
from verilays.cli import main
from verilays.mcp import summary
from verilays.worker import run_once

THRESHOLD = datetime.timedelta(minutes=5)


@pytest.fixture(autouse=True)
def fresh_checker_state(db):
    """Each test starts with no heartbeat and no stall episode."""
    db.execute("DELETE FROM verilays_checker_state")
    yield


def state_row(db):
    return db.execute("SELECT * FROM verilays_checker_state WHERE id = 1").fetchone()


def stall_events(webhook):
    return [body for body in webhook.received if body.get("event") == "checker_stalled"]


def check(db, now, url=None):
    return stall.check_and_alert(db, now, THRESHOLD, url)


def test_pending_inside_the_late_window_never_alerts(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    row = only_row(bookings)
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"

    # Past the deadline but inside the late window: the checker is legitimately still
    # waiting, so ageing from the deadline would false-alarm here.
    state = check(bookings, row["deadline_at"] + SECOND, url)
    assert not state["stalled"]
    state = check(bookings, late_deadline(row) - SECOND, url)
    assert not state["stalled"]
    assert stall_events(webhook) == []


def test_stall_alerts_once_past_the_threshold(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    stalled_at = late + THRESHOLD + SECOND

    state = check(bookings, stalled_at, url)
    assert state["stalled"] and state["stall_alerted"]

    state = check(bookings, stalled_at + SECOND, url)
    assert state["stalled"] and state["stall_alerted"]

    [event] = stall_events(webhook)
    assert event["test"] is False
    assert event["overdue_count"] == 1
    assert event["oldest_overdue_seconds"] == int((stalled_at - late).total_seconds())
    assert event["threshold_seconds"] == int(THRESHOLD.total_seconds())
    assert event["likely_cause"] == "worker_not_cycling"  # no heartbeat was ever written
    assert event["last_check_cycle_at"] is None
    assert "checker looks stopped" in event["text"]
    assert state_row(bookings)["stall_started_at"] == stalled_at


def test_many_overdue_actions_produce_one_alert(bookings, webhook):
    for room in (4, 5, 6):
        book_tool(writes=False)(room=room, start_time="10:00")
    first = bookings.execute(
        "SELECT * FROM verilays_actions ORDER BY created_at, action_id LIMIT 1").fetchone()
    late = late_deadline(first)
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"

    check(bookings, late + THRESHOLD + SECOND, url)
    check(bookings, late + THRESHOLD + 2 * SECOND, url)

    [event] = stall_events(webhook)
    assert event["overdue_count"] == 3


def test_action_resolving_before_the_threshold_never_alerts(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"

    state = check(bookings, late + THRESHOLD - SECOND, url)
    assert not state["stalled"]

    run_once(now=late + THRESHOLD - SECOND)  # the late window ends: missing, final
    assert only_row(bookings)["status"] == "missing"

    state = check(bookings, late + THRESHOLD + SECOND, url)
    assert not state["stalled"] and state["overdue_count"] == 0
    assert stall_events(webhook) == []


def test_episode_survives_the_hysteresis_band_without_realerting(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    stalled_at = late + THRESHOLD + SECOND
    check(bookings, stalled_at, url)
    assert len(stall_events(webhook)) == 1

    # Back inside the band (past the late deadline, under the threshold): the episode
    # stays open and alerted, so a slow drain doesn't flap or re-alert.
    state = check(bookings, late + SECOND, url)
    assert not state["stalled"] and state["overdue_count"] == 1
    assert state["stall_alerted"] and state["stall_started_at"] == stalled_at

    state = check(bookings, stalled_at + SECOND, url)
    assert state["stalled"] and state["stall_alerted"]
    assert len(stall_events(webhook)) == 1


def test_episode_clears_when_the_backlog_drains_and_a_new_stall_alerts_again(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    check(bookings, late + THRESHOLD + SECOND, url)
    assert len(stall_events(webhook)) == 1

    run_once(now=late + THRESHOLD + 2 * SECOND)  # worker recovers; the row resolves
    assert only_row(bookings)["status"] == "missing"
    saved = state_row(bookings)
    assert saved["stall_started_at"] is None and not saved["stall_alerted"]

    book_tool(writes=False)(room=5, start_time="10:00")
    late2 = late_deadline(bookings.execute(
        "SELECT * FROM verilays_actions WHERE status = 'pending'").fetchone())
    check(bookings, late2 + THRESHOLD + SECOND, url)
    assert len(stall_events(webhook)) == 2


def test_worker_pass_writes_the_heartbeat_even_with_nothing_pending(bookings):
    now = datetime.datetime(2026, 12, 9, 12, 0, tzinfo=datetime.timezone.utc)
    run_once(now=now)
    assert state_row(bookings)["last_check_cycle_at"] == now


def test_fresh_heartbeat_with_overdue_actions_reads_as_checks_failing(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    stalled_at = late + THRESHOLD + SECOND
    stall.record_cycle(bookings, stalled_at - SECOND)  # the worker cycled a second ago

    state = check(bookings, stalled_at, url)
    assert state["likely_cause"] == "checks_failing"
    [event] = stall_events(webhook)
    assert event["likely_cause"] == "checks_failing"
    assert "checks keep failing" in event["text"]


def test_webhook_down_leaves_the_episode_unalerted_for_the_next_check(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    stalled_at = late + THRESHOLD + SECOND

    webhook.answer = 500
    state = check(bookings, stalled_at, url)
    assert state["stalled"] and not state["stall_alerted"]
    assert state_row(bookings)["stall_started_at"] == stalled_at

    webhook.answer = 200
    state = check(bookings, stalled_at + SECOND, url)
    assert state["stall_alerted"]
    assert len(stall_events(webhook)) == 2  # the failed attempt reached it too; alerted once


def test_no_webhook_records_the_episode_and_alerts_once_one_is_configured(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    late = late_deadline(only_row(bookings))
    stalled_at = late + THRESHOLD + SECOND

    state = check(bookings, stalled_at, url=None)
    assert state["stalled"] and not state["stall_alerted"]
    assert stall_events(webhook) == []

    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    state = check(bookings, stalled_at + SECOND, url)
    assert state["stall_alerted"] and len(stall_events(webhook)) == 1


def test_quiet_period_with_nothing_pending_is_healthy(bookings, webhook):
    now = datetime.datetime(2026, 12, 9, 12, 0, tzinfo=datetime.timezone.utc)
    url = f"http://127.0.0.1:{webhook.server_address[1]}/hook"
    state = check(bookings, now, url)
    assert not state["stalled"] and state["overdue_count"] == 0
    assert stall_events(webhook) == []


def test_summary_reports_oldest_overdue_while_stalled_and_nothing_when_healthy(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")

    healthy = summary(DSN)["create_booking"]["still_checking"]
    assert "oldest_overdue" not in healthy

    # Move the action an hour into the past: its late deadline passed ~58 minutes ago,
    # well past the default 5m threshold. The summary reads the database clock.
    bookings.execute(
        "UPDATE verilays_actions SET created_at = now() - interval '1 hour',"
        " deadline_at = now() - interval '59 minutes'"
    )
    stalled = summary(DSN)["create_booking"]["still_checking"]
    assert stalled["pending"] == 1
    assert stalled["overdue_count"] == 1
    assert stalled["oldest_overdue"].endswith("ago")
    assert stalled["checker_heartbeat_age"] is None  # the worker never ran in this test


def test_cli_stall_check_exits_1_while_stalled_and_0_when_healthy(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.delenv("VERILAYS_WEBHOOK_URL", raising=False)

    result = CliRunner().invoke(main, ["stall-check"])
    assert result.exit_code == 0, result.output
    assert "healthy" in result.output

    book_tool(writes=False)(room=4, start_time="10:00")
    bookings.execute(
        "UPDATE verilays_actions SET created_at = now() - interval '1 hour',"
        " deadline_at = now() - interval '59 minutes'"
    )
    result = CliRunner().invoke(main, ["stall-check"])
    assert result.exit_code == 1, result.output
    assert "stalled" in result.output


def test_cli_test_event_proves_the_delivery_path(bookings, webhook, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    result = CliRunner().invoke(main, ["stall-check", "--test"])
    assert result.exit_code == 0, result.output
    [event] = stall_events(webhook)
    assert event["test"] is True
    assert "test" in event["text"].lower()
    # A test event is not a stall: no episode is recorded.
    assert state_row(bookings) is None
