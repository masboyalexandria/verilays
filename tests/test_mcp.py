import sys
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from click.testing import CliRunner

from tests.conftest import DSN
from tests.test_report import report, seed
from verilays.cli import main
from verilays.mcp import connect_read_only, list_actions, summary

PAST_DEADLINE = 120  # seed's deadline is a minute after the action


def statuses(result):
    return sorted(action["status"] for action in result["actions"])


def test_default_returns_final_failures_and_verified_duplicates_but_not_plain_verified(db):
    seed(db, "create_booking", "verified", params={"room": 1}, seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing")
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
    assert set(action) == {"action_id", "tool", "status", "final", "reason", "diff", "params", "run_id",
                           "span_id", "duplicate_of", "created_at"}


def test_newest_first_capped_at_50_with_truncated_set(db):
    for room in range(51):
        seed(db, "create_booking", "missing", params={"room": room})

    result = list_actions(DSN)

    rooms = [action["params"]["room"] for action in result["actions"]]
    assert rooms == list(range(50, 0, -1))
    assert result["truncated"] is True


def test_status_replaces_the_needs_attention_default(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing")

    assert statuses(list_actions(DSN, status=["verified"])) == ["verified"]


def test_tool_keeps_only_that_tools_actions(db):
    seed(db, "create_booking", "missing")
    seed(db, "cancel_booking", "missing")

    [action] = list_actions(DSN, tool="cancel_booking")["actions"]

    assert action["tool"] == "cancel_booking"


def test_run_id_returns_the_whole_run_verified_included(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1")
    seed(db, "create_booking", "missing", run_id="trace-2")

    result = list_actions(DSN, run_id="trace-1")

    assert statuses(result) == ["missing", "verified"]
    assert {action["run_id"] for action in result["actions"]} == {"trace-1"}


def test_status_narrows_a_run(db):
    seed(db, "create_booking", "verified", run_id="trace-1", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "missing", run_id="trace-1")

    assert statuses(list_actions(DSN, run_id="trace-1", status=["missing"])) == ["missing"]


@pytest.mark.parametrize("since", ["1h", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()])
def test_since_takes_a_duration_or_an_iso_timestamp(db, since):
    seed(db, "create_booking", "missing", params={"room": 1}, seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing", params={"room": 2})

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
        seed(db, "create_booking", "missing", params={"room": room})

    result = list_actions(DSN, limit=3)

    assert len(result["actions"]) == 3
    assert result["truncated"] is truncated


@pytest.mark.parametrize("limit", [0, -1])
def test_limit_below_one_is_refused(db, limit):
    with pytest.raises(ValueError):
        list_actions(DSN, limit=limit)


def test_summary_counts_equal_what_list_actions_returns_with_pending(db):
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "verified", seconds_ago=PAST_DEADLINE)
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})
    seed(db, "create_booking", "mismatch", evidence={"diff": {}})  # before its deadline
    seed(db, "create_booking", "pending")
    seed(db, "send_email", "missing")

    counts = summary(DSN)

    for tool, by_status in counts.items():
        for status, group in by_status.items():
            if status == "not_final":
                continue
            listed = list_actions(DSN, status=[status], tool=tool, include_pending=True)
            assert group["count"] == len(listed["actions"])
    assert counts["create_booking"]["mismatch"]["count"] == 2
    assert counts["create_booking"]["pending"]["count"] == 1
    assert counts["create_booking"]["not_final"] == 2
    assert counts["send_email"]["missing"]["count"] == 1
    assert counts["send_email"]["not_final"] == 0


def test_summary_of_only_pending_actions_is_not_empty(db):
    seed(db, "create_booking", "pending")
    seed(db, "create_booking", "verified")  # before its deadline

    counts = summary(DSN)["create_booking"]

    assert counts["pending"]["count"] == 1
    assert counts["verified"]["count"] == 1
    assert counts["not_final"] == 2


def test_summary_since_leaves_an_older_action_out(db):
    seed(db, "create_booking", "missing", seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing")

    assert summary(DSN, since="1h")["create_booking"]["missing"]["count"] == 1


def test_summary_gives_each_status_its_oldest_created_at(db):
    stuck = seed(db, "create_booking", "missing", seconds_ago=2 * 3600)
    seed(db, "create_booking", "missing")
    spike = seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": {}})

    counts = summary(DSN)["create_booking"]

    created = {a["action_id"]: a["created_at"] for a in list_actions(DSN)["actions"]}
    assert counts["missing"]["oldest_created_at"] == created[str(stuck)]
    assert counts["mismatch"]["oldest_created_at"] == created[str(spike)]


def test_summary_groups_a_status_by_the_fields_that_differed(db):
    room = {"room": {"expected": 101, "got": 102}}
    date = {"date": {"expected": "2026-12-01", "got": "2026-12-02"}}
    for _ in range(3):
        seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE + 10, evidence={"diff": room})
    newest = seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE,
                  evidence={"diff": {**room, **date}})
    seed(db, "create_booking", "missing")
    seed(db, "create_booking", "mismatch", seconds_ago=PAST_DEADLINE, evidence={"diff": "not an object"})

    counts = summary(DSN)["create_booking"]

    assert counts["mismatch"]["count"] == 5
    assert counts["mismatch"]["by_field"] == {
        "room": {"count": 4, "example_action_id": str(newest)},
        "date": {"count": 1, "example_action_id": str(newest)},
    }
    assert "by_field" not in counts["missing"]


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
