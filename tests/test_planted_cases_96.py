"""Planted-case fixtures for issue #96: the three ways an agent's claim can be wrong.

Each test plants one case in the bookings table and pins the verdict the
worker must reach. The claim (what the tool reports), the store state (what
the table actually holds) and the expected verdict are spelled out in every
test, and the checks run through the saved-check path (action.postgres),
where the check is data in the action row rather than a verify function:

- the claim matches the store              -> verified  (the control)
- the claimed record was never written     -> missing   (absence, by key)
- the record's value differs from the claim -> mismatch (with the field diff)
- the record changes after it verified     -> ambiguous (changed_after_verify)
"""

import datetime

import psycopg

import verilays
from tests.conftest import DSN
from verilays.worker import run_once

SECOND = datetime.timedelta(seconds=1)


def bookings_conn():
    return psycopg.connect(DSN)


def booking_tool(writes="as_claimed"):
    """A create_booking tool whose check is saved as data.

    writes: "as_claimed" saves the booking it reports; "nothing" reports an
    id it never saved; "wrong_room" saves a different room than it reports.
    """

    @verilays.action.postgres("create_booking", db="bookings", table="bookings",
                              lookup_field="id", fields_to_compare=["room", "start_time"])
    def create_booking(room, start_time):
        if writes == "nothing":
            return {"id": 999}
        with bookings_conn() as conn:
            row = conn.execute(
                "INSERT INTO bookings (room, start_time) VALUES (%s, %s) RETURNING id",
                (room if writes == "as_claimed" else room + 1, start_time),
            ).fetchone()
        return {"id": row[0]}

    return create_booking


def only_row(db):
    rows = db.execute("SELECT * FROM verilays_actions").fetchall()
    assert len(rows) == 1
    return rows[0]


def test_claim_that_matches_the_store_is_verified(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    booking_tool()(room=4, start_time="10:00")

    run_once()

    row = only_row(bookings)
    assert row["status"] == "verified"
    assert row["evidence"] == {"key": {"id": 1}}


def test_planted_missing_record_is_missing_after_the_deadline(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    bookings.execute("INSERT INTO bookings (room, start_time) VALUES (4, '10:00')")  # decoy, id 1
    booking_tool(writes="nothing")(room=4, start_time="10:00")  # claims {"id": 999}, wrote nothing
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - SECOND)
    row = only_row(bookings)
    assert row["status"] == "pending"  # absence is only final at the deadline
    assert row["evidence"] == {"key": {"id": 999}}

    run_once(now=deadline)

    row = only_row(bookings)
    assert row["status"] == "missing"
    assert row["evidence"] == {"key": {"id": 999}}


def test_changed_value_is_a_mismatch_with_the_field_diff(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    booking_tool(writes="wrong_room")(room=4, start_time="10:00")  # claims room 4, saves room 5

    run_once()

    row = only_row(bookings)
    assert row["status"] == "mismatch"
    assert row["evidence"] == {"key": {"id": 1}, "diff": {"room": {"expected": 4, "got": "5"}}}


def test_overwritten_after_verified_is_ambiguous_and_final(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    booking_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "verified"

    bookings.execute("UPDATE bookings SET room = 7 WHERE id = 1")  # someone else moves it
    run_once(now=deadline - 20 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "ambiguous"
    assert row["evidence"] == {
        "changed_after_verify": True,
        "key": {"id": 1},
        "diff": {"room": {"expected": 4, "got": "7"}},
    }

    bookings.execute("UPDATE bookings SET room = 4 WHERE id = 1")  # changed back: still final
    run_once(now=deadline - 10 * SECOND)

    row = only_row(bookings)
    assert row["status"] == "ambiguous"
    assert row["attempts"] == 2
