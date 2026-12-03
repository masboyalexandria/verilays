"""A correct write that only shows up after the deadline is verified_late, not missing (#55)."""

import pytest

import verilays
from tests.conftest import DSN
from tests.test_report import report, seed
from tests.test_worker import SECOND, book_tool, in_trace, late_deadline, only_row
from verilays import worker
from verilays.checks import CheckResult
from verilays.mcp import list_actions, summary
from verilays.platforms import describe
from verilays.report import attention_line
from verilays.worker import run_once

PAST_LATE_WINDOW = 180  # seed's deadline is a minute after the action; its late window ends a minute after that


def test_write_that_lands_after_the_deadline_is_verified_late(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")  # says {"id": 999}, wrote nothing yet
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "missing"

    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")  # the slow queue lands it
    run_once(now=deadline + 30 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "verified_late"
    assert row["evidence"] == {"key": {"id": 999}, "late_by_seconds": 30}
    assert row["checker_version"]


def test_mismatch_corrected_after_the_deadline_is_verified_late(bookings):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET start_time = '11:00'")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "mismatch"

    bookings.execute("UPDATE bookings SET start_time = '10:00'")  # corrected, but after the deadline
    run_once(now=deadline + 20 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "verified_late"
    assert row["evidence"]["late_by_seconds"] == 20


def test_write_that_lands_after_the_late_window_stays_missing(bookings):
    book_tool(writes=False)(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline)
    run_once(now=late - SECOND)  # the last check inside the window
    assert only_row(bookings)["attempts"] == 2

    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")
    run_once(now=late + 30 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "missing"  # the window has ended; the verdict is final
    assert row["attempts"] == 2


def test_first_check_after_the_deadline_finds_the_write_late(bookings):
    book_tool()(room=4, start_time="10:00")  # written at once; the worker was down until after the deadline
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline + 10 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "verified_late"
    assert row["evidence"]["late_by_seconds"] == 10


def test_a_check_that_raises_inside_the_late_window_keeps_missing_until_it_recovers(db):
    state = {"down": False, "found": False}

    def verify(params, result, ctx):
        if state["down"]:
            raise ConnectionError("crm is down")
        return CheckResult.verified() if state["found"] else CheckResult.not_found()

    @verilays.action(tool_name="notify", system="crm", verify=verify)
    def notify():
        return None

    notify()
    deadline = only_row(db)["deadline_at"]

    run_once(now=deadline)
    assert only_row(db)["status"] == "missing"

    state["down"] = True
    run_once(now=deadline + 10 * SECOND)
    assert only_row(db)["status"] == "missing"  # not expired: the check may recover inside the window

    state["down"] = False
    state["found"] = True
    run_once(now=deadline + 20 * SECOND)

    row = only_row(db)
    assert row["status"] == "verified_late"
    assert row["evidence"]["late_by_seconds"] == 20


def test_a_delete_that_lands_after_the_deadline_is_verified_late(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (7, 4, '10:00')")

    @verilays.action.postgres("cancel_booking", db="bookings", table="bookings",
                              lookup_field="id", fields_to_compare=[], exists=False)
    def cancel_booking(id):
        return {"id": id}  # claims the row is deleted; it isn't yet

    cancel_booking(id=7)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "mismatch"  # the row outlived the deadline

    bookings.execute("DELETE FROM bookings WHERE id = 7")
    run_once(now=deadline + 15 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "verified_late"
    assert row["evidence"]["late_by_seconds"] == 15


class FakePlatform:
    """Records what the worker sends; turned on by FAKE_PLATFORM_KEY like a real platform's key."""
    name = "fake"
    env = "FAKE_PLATFORM_KEY"

    def __init__(self):
        self.sent = []
        opened.append(self)

    def send(self, row, status, evidence):
        self.sent.append((status, evidence))

    def flush(self):
        pass


opened = []


@pytest.fixture
def platform(monkeypatch):
    opened.clear()
    monkeypatch.setattr(worker, "PLATFORMS", [FakePlatform])
    monkeypatch.setenv("FAKE_PLATFORM_KEY", "secret")
    yield opened


def test_verified_late_is_sent_to_platforms_replacing_the_missing_score(bookings, platform):
    book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline)
    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")
    run_once(now=deadline + 30 * SECOND)

    sent = [entry for p in platform for entry in p.sent]
    assert [status for status, _ in sent] == ["missing", "verified_late"]
    assert sent[1][1]["late_by_seconds"] == 30
    assert sent[1][1]["checker_version"]


def test_the_platform_text_says_verified_late_and_how_late():
    text = describe("verified_late", {"key": {"id": 1}, "late_by_seconds": 185, "checker_version": "0.0.3"})

    assert text.splitlines() == [
        "Verified late: the record is in the system, but it was first seen after the deadline",
        "Looked up id=1",
        "First seen 3 minutes 5 seconds after the deadline",
        "Checked by verilays 0.0.3",
    ]
    assert "First seen 45 seconds after the deadline" in describe("verified_late", {"late_by_seconds": 45})
    assert "First seen 1 hour after the deadline" in describe("verified_late", {"late_by_seconds": 3600})


def test_the_report_counts_verified_late_apart_from_verified_and_failures(db, monkeypatch):
    seed(db, "create_booking", "verified")
    seed(db, "create_booking", "verified_late", evidence={"late_by_seconds": 180})
    seed(db, "create_booking", "missing", seconds_ago=PAST_LATE_WINDOW)

    out = report(monkeypatch)

    assert out.splitlines()[:2] == [
        "                verified  verified_late  missing",
        "create_booking         1              1        1",
    ]
    attention = out.split("Needs attention\n")[1]
    assert "missing" in attention
    assert "verified_late" not in attention  # it checked out; it is not a failure


def test_the_report_line_for_a_verified_late_action_says_how_late(db):
    action_id = seed(db, "create_booking", "verified_late", evidence={"late_by_seconds": 180})
    row = db.execute("SELECT * FROM verilays_actions WHERE action_id = %s", (action_id,)).fetchone()

    line = attention_line(row)

    assert line.startswith(f"{str(action_id)[:8]}  verified_late")
    assert "first seen 0:03:00 after the deadline" in line


def test_a_missing_action_inside_its_late_window_is_not_final(db):
    seed(db, "create_booking", "missing", seconds_ago=90)  # deadline 30s ago; the late window ends in 30s

    assert list_actions(DSN)["actions"] == []

    [action] = list_actions(DSN, include_pending=True)["actions"]
    assert action["status"] == "missing"
    assert action["final"] is False


def test_a_verified_late_action_is_final_and_says_how_late(db):
    seed(db, "create_booking", "verified_late", seconds_ago=PAST_LATE_WINDOW,
         evidence={"late_by_seconds": 180})

    [action] = list_actions(DSN, status=["verified_late"])["actions"]

    assert action["final"] is True
    assert "first seen 0:03:00 after the deadline" in action["reason"]


def test_the_summary_counts_verified_late_apart_and_keeps_an_in_window_missing_checking(db):
    seed(db, "create_booking", "verified_late", seconds_ago=PAST_LATE_WINDOW,
         evidence={"late_by_seconds": 180})
    seed(db, "create_booking", "missing", seconds_ago=90)  # inside its late window: can still turn verified_late
    seed(db, "create_booking", "missing", seconds_ago=3600)

    tool = summary(DSN)["create_booking"]

    assert tool["verified_late"] == 1
    assert tool["verified"] == 0
    assert tool["still_checking"] == {"missing": 1}
    assert tool["needs_attention"]["missing"]["count"] == 1
