import asyncio
import logging
import threading
import time

import psycopg
import pytest

import verilays
from verilays.checks import CheckResult
from tests.conftest import DSN


@pytest.fixture
def run(bookings, monkeypatch):
    """A run that collects check_now outcomes, as the LangGraph middleware will start one."""
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    monkeypatch.setattr(verilays, "CHECK_NOW_SECONDS", 0.5)
    checks = []
    token = verilays._checks.set(checks)
    yield checks
    verilays._checks.reset(token)
    for connections in verilays._connections.values():
        for conn in connections.values():
            conn.close()
    verilays._connections.clear()
    verilays._warned_no_run.clear()


def insert_booking(room, start_time):
    with psycopg.connect(DSN) as conn:
        return conn.execute("INSERT INTO bookings (room, start_time) VALUES (%s, %s) RETURNING id",
                            (room, start_time)).fetchone()[0]


@verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room", "start_time"],
                          check_now=True)
def book(room, start_time):
    return {"id": insert_booking(room, start_time)}


def test_a_write_that_landed_is_confirmed_and_the_tool_returns_unchanged(run):
    assert book(room=4, start_time="10:00") == {"id": 1}

    assert run == [{"tool": "book", "status": "confirmed", "evidence": {"key": {"id": 1}}}]


def test_a_wrong_write_looks_wrong_with_the_diff(run):
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
    def book_wrong_room(room):
        return {"id": insert_booking(room + 1, "10:00")}

    book_wrong_room(room=4)

    assert run == [{"tool": "book_wrong_room", "status": "looks_wrong",
                    "evidence": {"key": {"id": 1}, "diff": {"room": {"expected": 4, "got": "5"}}}}]


def test_a_write_that_never_lands_is_not_confirmed_yet_after_the_window(run):
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
    def claim_booking(room):
        return {"id": 99}

    started = time.monotonic()
    claim_booking(room=4)

    assert 0.5 <= time.monotonic() - started < 1.5
    assert run == [{"tool": "claim_booking", "status": "not_confirmed_yet", "evidence": {"key": {"id": 99}}}]


def test_a_write_that_lands_during_the_window_is_confirmed(run):
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
    def book_in_background(room):
        threading.Timer(0.2, insert_booking, (room, "10:00")).start()
        return {"id": 1}

    book_in_background(room=4)

    assert run[0]["status"] == "confirmed"


def test_a_missing_setting_leaves_it_not_confirmed_yet_and_the_tool_still_returns(run, monkeypatch, caplog):
    monkeypatch.delenv("VERILAYS_POSTGRES")

    assert book(room=4, start_time="10:00") == {"id": 1}

    assert run == [{"tool": "book", "status": "not_confirmed_yet", "evidence": {}}]
    assert "VERILAYS_POSTGRES is not set" in caplog.text


def test_a_database_that_is_down_is_tried_again_on_the_next_call(run, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", "postgresql://verilays:verilays@localhost:1/verilays")
    book(room=4, start_time="10:00")
    assert run[-1]["status"] == "not_confirmed_yet"
    assert verilays._connections["postgres"] == {}

    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    book(room=5, start_time="11:00")
    assert run[-1]["status"] == "confirmed"


def test_a_connection_dropped_while_idle_reconnects_within_the_same_call(run, db):
    book(room=4, start_time="10:00")
    [conn] = verilays._connections["postgres"].values()
    db.execute("SELECT pg_terminate_backend(%s)", (conn.info.backend_pid,))

    book(room=5, start_time="11:00")

    assert run[-1]["status"] == "confirmed"


def test_a_stuck_check_does_not_hold_the_tool_past_the_window(run):
    @verilays.action(system="crm", verify=lambda params, result, row: time.sleep(3), check_now=True)
    def add_lead(email):
        return {"id": 7}

    started = time.monotonic()
    assert add_lead(email="dana@example.com") == {"id": 7}

    assert time.monotonic() - started < 1
    assert run == [{"tool": "add_lead", "status": "not_confirmed_yet", "evidence": {}}]


def test_every_call_shares_one_read_only_connection(run):
    book(room=4, start_time="10:00")
    book(room=5, start_time="11:00")

    [conn] = verilays._connections["postgres"].values()
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("INSERT INTO bookings (room) VALUES (6)")


def test_nothing_is_stored_and_the_worker_still_checks_the_action(run, db):
    book(room=4, start_time="10:00")

    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    assert (row["status"], row["evidence"], row["attempts"]) == ("pending", None, 0)


def test_a_custom_verify_gets_the_saved_arguments_and_the_action_row(run):
    seen = []

    def verify(params, result, row):
        seen.append((params, result, row["action_type"], row["status"]))
        return CheckResult.verified()

    @verilays.action(system="crm", verify=verify, check_now=True)
    def add_lead(email):
        return {"id": 7}

    add_lead(email="dana@example.com")

    assert seen == [({"email": "dana@example.com"}, {"id": 7}, "add_lead", "pending")]
    assert run == [{"tool": "add_lead", "status": "confirmed", "evidence": {}}]


def test_a_verify_that_raises_leaves_it_not_confirmed_yet(run):
    def verify(params, result, row):
        raise RuntimeError("boom")

    @verilays.action(system="crm", verify=verify, check_now=True)
    def add_lead(email):
        return {"id": 7}

    assert add_lead(email="dana@example.com") == {"id": 7}
    assert run == [{"tool": "add_lead", "status": "not_confirmed_yet", "evidence": {}}]


def test_an_async_tool_is_checked_without_blocking_the_event_loop(run):
    ticks = []

    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
    async def claim_booking(room):
        return {"id": 99}

    async def tick():
        for _ in range(3):
            ticks.append(time.monotonic())
            await asyncio.sleep(0.1)

    async def main():
        return await asyncio.gather(claim_booking(room=4), tick())

    [result, _] = asyncio.run(main())

    assert result == {"id": 99}
    assert len(ticks) == 3 and ticks[-1] - ticks[0] < 0.4  # ran while the check waited
    assert run[0]["status"] == "not_confirmed_yet"


def test_without_check_now_nothing_is_checked(run):
    @verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"])
    def book_unchecked(room):
        return {"id": insert_booking(room, "10:00")}

    book_unchecked(room=4)

    assert run == []


def test_without_a_run_the_tool_is_not_checked_and_warns_once(bookings, monkeypatch, caplog):
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    caplog.set_level(logging.WARNING)

    started = time.monotonic()
    book(room=4, start_time="10:00")
    book(room=5, start_time="11:00")

    assert time.monotonic() - started < 0.5
    assert not verilays._connections
    assert caplog.text.count("book has check_now but isn't checked right away") == 1
    verilays._warned_no_run.clear()
