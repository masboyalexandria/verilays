import sys

import psycopg
import pytest
from click.testing import CliRunner

from tests.conftest import DSN
from tests.test_report import report, seed
from verilays.cli import main
from verilays.mcp import connect_read_only, list_actions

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
