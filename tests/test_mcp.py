import sys
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from click.testing import CliRunner

from tests.conftest import DSN
from tests.test_report import report, seed
from verilays.cli import main
from verilays.mcp import connect_read_only, list_actions, summary

PAST_DEADLINE = 180  # seed's deadline is a minute after the action; its late window ends a minute after that


def statuses(result):
    return sorted(action["status"] for action in result["actions"])


def test_default_returns_final_failures_and_verified_duplicates_but_not_plain_verified(db):
    seed(db, "create_booking", "verified", params={"room": 1}, seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "failed", error="RuntimeError('api down')")
    seed(db, "create_booking", "expired", error="ConnectionError('crm is down')")
    seed(db, "create_booking", "ambiguous", evidence={"changed_after_verify": True})
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
         evidence={"diff": {"room": {"expected": 4, "got": 5}}})
    first = seed(db, "create_booking", "verified", params={"room": 9}, seconds_ago=PAST_DEADLINE + 15)
    second = seed(db, "create_booking", "verified", params={"room": 9}, duplicate_of=first,
                  seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN)

    assert statuses(result) == ["ambiguous", "expired", "failed", "mismatch", "missing", "verified"]
    duplicate = next(a for a in result["actions"] if a["status"] == "verified")
    assert duplicate["action_id"] == str(second)
    assert duplicate["duplicate_of"] == str(first)
    assert all(action["final"] for action in result["actions"])
    assert result["truncated"] is False


def test_verdicts_that_can_still_change_are_left_out(db):
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "pending")
    seed(db, "create_booking", "check_error", error="VERILAYS_POSTGRES_BOOKINGS is not set")
    first = seed(db, "create_booking", "verified", params={"room": 9}, seconds_ago=15)
    seed(db, "create_booking", "verified", params={"room": 9}, duplicate_of=first)  # before its deadline

    assert list_actions(DSN)["actions"] == []


def test_an_action_has_the_reason_from_the_report_and_no_internal_columns(db, monkeypatch):
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
         evidence={"diff": {"start_time": {"expected": "10:00", "got": "11:00:00"}}})

    [action] = list_actions(DSN)["actions"]

    report_line = report(monkeypatch).split("Needs attention\n")[1].splitlines()[0]
    assert action["reason"] == report_line
    assert action["diff"] == {"start_time": {"expected": "10:00", "got": "11:00:00"}}
    assert action["params"] == {"room": 4, "start_time": "10:00"}
    assert set(action) == {"action_id", "tool", "status", "final", "reason", "diff", "optional_differences",
                            "params", "run_id",
                           "span_id", "duplicate_of", "created_at", "checker_version"}
    assert action["checker_version"] is None  # seeded by hand, no worker verdict behind it


def test_newest_first_capped_at_50_with_truncated_set(db):
    for room in range(51):
        seed(db, "create_booking", "missing", params={"room": room}, seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN)

    rooms = [action["params"]["room"] for action in result["actions"]]
    assert rooms == list(range(50, 0, -1))
    assert result["truncated"] is True


def test_status_replaces_the_needs_attention_default(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing")

    assert statuses(list_actions(DSN, status=["verified"])) == ["verified"]


def test_tool_keeps_only_that_tools_actions(db):
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "cancel_booking", "missing", seconds_ago=PAST_DEADLINE)

    [action] = list_actions(DSN, tool="cancel_booking")["actions"]

    assert action["tool"] == "cancel_booking"


def test_run_id_returns_the_whole_run_verified_included(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-2", seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN, run_id="trace-1")

    assert statuses(result) == ["missing", "verified"]
    assert {action["run_id"] for action in result["actions"]} == {"trace-1"}


def test_status_narrows_a_run(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1", seconds_ago=PAST_DEADLINE)

    assert statuses(list_actions(DSN, run_id="trace-1", status=["missing"])) == ["missing"]


@pytest.mark.parametrize("since", ["1h", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()])
def test_since_takes_a_duration_or_an_iso_timestamp(db, since):
    seed(db, "create_booking", "missing", params={"room": 1}, seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing", params={"room": 2}, seconds_ago=PAST_DEADLINE)

    [action] = list_actions(DSN, since=since)["actions"]

    assert action["params"] == {"room": 2}


def test_since_that_is_neither_format_is_refused(db):
    with pytest.raises(ValueError):
        list_actions(DSN, since="yesterday")


def test_include_pending_returns_a_mismatch_before_its_deadline_as_not_final(db):
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline

    [action] = list_actions(DSN, include_pending=True)["actions"]

    assert action["status"] == "mismatch"
    assert action["final"] is False


@pytest.mark.parametrize("rows, truncated", [(3, False), (4, True)])
def test_truncated_only_when_more_rows_matched_than_limit(db, rows, truncated):
    for room in range(rows):
        seed(db, "create_booking", "missing", params={"room": room}, seconds_ago=PAST_DEADLINE)

    result = list_actions(DSN, limit=3)

    assert len(result["actions"]) == 3
    assert result["truncated"] is truncated


@pytest.mark.parametrize("limit", [0, -1])
def test_limit_below_one_is_refused(db, limit):
    with pytest.raises(ValueError):
        list_actions(DSN, limit=limit)


def test_summary_puts_each_action_in_one_place(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "pending")
    seed(db, "send_email", "missing", seconds_ago=PAST_DEADLINE)

    tools = summary(DSN)

    assert tools["create_booking"]["verified"] == 2
    assert tools["create_booking"]["verified_late"] == 0
    assert tools["create_booking"]["needs_attention"]["mismatch"]["count"] == 1
    assert tools["create_booking"]["still_checking"] == {"mismatch": 1, "pending": 1}
    assert tools["send_email"]["needs_attention"]["missing"]["count"] == 1
    assert tools["send_email"]["verified"] == 0
    assert tools["send_email"]["still_checking"] == {}


def test_summary_needs_attention_counts_equal_what_list_actions_returns(db):
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "failed", error="RuntimeError('api down')")
    seed(db, "send_email", "expired", error="ConnectionError('smtp is down')")

    for tool, counts in summary(DSN).items():
        for status, group in counts["needs_attention"].items():
            assert group["count"] == len(list_actions(DSN, status=[status], tool=tool)["actions"])


def test_summary_of_only_pending_actions_is_not_empty(db):
    seed(db, "create_booking", "pending")
    seed(db, "create_booking", "verified")  # before its deadline

    assert summary(DSN) == {"create_booking": {
        "needs_attention": {}, "verified": 0, "verified_late": 0,
        "still_checking": {"pending": 1, "verified": 1},
        "systems": ["postgres"]}}


def test_summary_since_leaves_an_older_action_out(db):
    seed(db, "create_booking", "missing", seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)

    assert summary(DSN, since="1h")["create_booking"]["needs_attention"]["missing"]["count"] == 1


def test_summary_says_how_long_ago_each_status_began(db):
    seed(db, "create_booking", "missing", seconds_ago=2 * 86400 + 7 * 3600 + 30)
    seed(db, "create_booking", "missing")
    seed(db, "create_booking", "mismatch", seconds_ago=5 * 3600 + 40 * 60 + 10, evidence={"diff": {}})

    needs_attention = summary(DSN)["create_booking"]["needs_attention"]

    assert needs_attention["missing"]["oldest"] == "2d 7h ago"
    assert needs_attention["mismatch"]["oldest"] == "5h 40m ago"


def test_summary_groups_a_status_by_the_fields_that_differed(db):
    room = {"room": {"expected": 101, "got": 102}}
    date = {"date": {"expected": "2026-12-01", "got": "2026-12-02"}}
    for _ in range(3):
        seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE + 10, evidence={"diff": room})
    newest = seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
                  evidence={"diff": {**room, **date}})
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": "not an object"})
    seed(db, "create_booking", "mismatch", evidence={"diff": room})  # before its deadline: not counted
    seed(db, "create_booking", "missing", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE, evidence={"diff": room})

    needs_attention = summary(DSN)["create_booking"]["needs_attention"]

    assert needs_attention["mismatch"]["count"] == 5
    by_field = needs_attention["mismatch"]["by_field"]
    assert {field: (entry["count"], entry["example_action_id"]) for field, entry in by_field.items()} == {
        "room": (4, str(newest)),
        "date": (1, str(newest)),
    }
    assert "by_field" not in needs_attention["missing"]


BOOKING_CHECK = {"table": "bookings", "fields_to_compare": {"room": "room", "start_time": "start_time"},
                 "expected": None}
DAY = 86400


def checked(db, tool, status, seconds_ago, diff=None):
    """An action from action.postgres comparing room and start_time, final, with that diff."""
    evidence = {"diff": diff} if diff else None
    action_id = seed(db, tool, status, evidence=evidence, seconds_ago=seconds_ago)
    db.execute("UPDATE verilays_actions SET \"check\" = %s WHERE action_id = %s",
               (psycopg.types.json.Jsonb(BOOKING_CHECK), action_id))
    return action_id


def failing_since_at(db, action_id):
    return db.execute("SELECT created_at FROM verilays_actions WHERE action_id = %s",
                      (action_id,)).fetchone()["created_at"].isoformat()


def by_field(since=None):
    return summary(DSN, since=since)["create_booking"]["needs_attention"]["mismatch"]["by_field"]


ROOM = {"room": {"expected": 4, "got": 5}}
START = {"start_time": {"expected": "10:00", "got": "11:00:00"}}


def test_failing_since_restarts_after_the_field_matched_again(db):
    checked(db, "create_booking", "mismatch", 7 * DAY, ROOM)
    checked(db, "create_booking", "verified", DAY)
    today = checked(db, "create_booking", "mismatch", 3600, ROOM)
    checked(db, "create_booking", "mismatch", PAST_DEADLINE, ROOM)

    assert by_field()["room"]["failing_since_at"] == failing_since_at(db, today)
    assert by_field()["room"]["failing_since"] == "1h ago"


def test_failing_since_is_per_field_while_another_field_keeps_failing(db):
    week = checked(db, "create_booking", "mismatch", 7 * DAY, START)
    checked(db, "create_booking", "mismatch", 2 * DAY, {**START, **ROOM})
    checked(db, "create_booking", "mismatch", DAY, START)  # room matched here
    room_broke = checked(db, "create_booking", "mismatch", 3600, {**START, **ROOM})

    fields = by_field()

    assert fields["start_time"]["failing_since_at"] == failing_since_at(db, week)
    assert fields["room"]["failing_since_at"] == failing_since_at(db, room_broke)


def test_failing_since_of_a_field_that_never_matched_is_its_first_failure(db):
    checked(db, "create_booking", "missing", 3 * DAY)  # compared nothing: not a match
    first = checked(db, "create_booking", "mismatch", 2 * DAY, ROOM)
    checked(db, "create_booking", "mismatch", DAY, ROOM)

    assert by_field()["room"]["failing_since_at"] == failing_since_at(db, first)


def test_failing_since_looks_back_beyond_since(db):
    first = checked(db, "create_booking", "mismatch", 7 * DAY, ROOM)
    checked(db, "create_booking", "mismatch", 1800, ROOM)

    assert by_field(since="1h")["room"]["failing_since_at"] == failing_since_at(db, first)


def test_failing_since_is_none_once_the_field_matched_after_its_last_failure(db):
    checked(db, "create_booking", "mismatch", 2 * DAY, ROOM)
    checked(db, "create_booking", "verified", DAY)

    assert by_field()["room"]["failing_since"] is None


def test_summary_says_which_systems_checked_each_tool(db):
    seed(db, "create_booking", "missing")
    moved = seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    db.execute("UPDATE verilays_actions SET system = 'custom' WHERE action_id = %s", (moved,))
    seed(db, "send_email", "missing")

    tools = summary(DSN)

    assert tools["create_booking"]["systems"] == ["custom", "postgres"]
    assert tools["send_email"]["systems"] == ["postgres"]


def test_summary_since_compares_with_the_window_before(db):
    seed(db, "create_booking", "mismatch", seconds_ago=30 * 60, evidence={"diff": {}})  # this hour
    seed(db, "create_booking", "mismatch", seconds_ago=90 * 60, evidence={"diff": {}})  # the hour before
    seed(db, "create_booking", "missing", seconds_ago=90 * 60)
    seed(db, "create_booking", "verified", seconds_ago=90 * 60)
    seed(db, "create_booking", "missing", seconds_ago=3 * 3600)  # older than both: left out
    seed(db, "send_email", "missing", seconds_ago=90 * 60)  # recovered: nothing this hour

    tools = summary(DSN, since="1h")

    assert list(tools["create_booking"])[:2] == ["needs_attention", "previous_window"]
    assert tools["create_booking"]["needs_attention"]["mismatch"]["count"] == 1
    assert "missing" not in tools["create_booking"]["needs_attention"]
    assert tools["create_booking"]["verified"] == 0
    assert tools["create_booking"]["previous_window"] == {"mismatch": 1, "missing": 1}
    assert tools["send_email"]["needs_attention"] == {}
    assert tools["send_email"]["previous_window"] == {"missing": 1}


def test_summary_without_since_has_no_previous_window(db):
    seed(db, "create_booking", "missing")

    assert "previous_window" not in summary(DSN)["create_booking"]


def test_summary_of_an_empty_store_is_empty(db):
    assert summary(DSN) == {}


def test_the_store_connection_refuses_writes(db):
    with connect_read_only(DSN) as conn:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM verilays_actions")


def test_mcp_without_a_dsn_fails_with_a_clear_message(monkeypatch):
    monkeypatch.delenv("VERILAYS_DSN", raising=False)

    result = CliRunner().invoke(main, ["mcp"])

    assert result.exit_code != 0
    assert "set VERILAYS_DSN" in result.output


def test_mcp_without_the_extra_says_to_install_it(monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.setitem(sys.modules, "mcp", None)  # as if `mcp` isn't installed

    result = CliRunner().invoke(main, ["mcp"])

    assert result.exit_code != 0
    assert "verilays[mcp]" in result.output
