"""One tester run: place the call, then wait for the worker's verdicts on what the caller noted."""
import contextlib
import datetime
import logging
import secrets
import time

import psycopg
from opentelemetry import trace
from psycopg.rows import dict_row

from verilays.platforms import describe
from verilays.systems import google_calendar
from verilays.tester.slot import TIMEZONE
from verilays.worker import run_once

log = logging.getLogger("verilays")

ACTION_NAMES = {"tester_booking": "booking", "tester_cancellation": "cancellation"}


class StoreDown(Exception):
    pass


def check_store(dsn):
    """Raise StoreDown unless the action store answers: init() only warns, and a call whose notes can't be
    saved checks nothing.
    """
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error as e:
        raise StoreDown(f"can't reach the action store in VERILAYS_DSN: {e}") from None


class CalendarDown(Exception):
    pass


def booked_times(calendar_id, email, since) -> set:
    """Start times from `since` on that already have an invite to `email`, cancelled ones too.

    Every run books under the same address, so an invite already there must not count for this call.
    Raises CalendarDown when the calendar can't be read: better to find out before dialing.
    """
    times, page = set(), None
    try:
        while True:
            found = google_calendar._service().events().list(
                calendarId=calendar_id, timeMin=since.isoformat(), singleEvents=True, showDeleted=True,
                pageToken=page).execute()
            times |= {google_calendar._event_time(event["start"]) for event in found.get("items", [])
                      if "start" in event and google_calendar._attendee(event, email=email)}
            page = found.get("nextPageToken")
            if not page:
                return times
    except Exception as e:
        raise CalendarDown(f"can't read the calendar in VERILAYS_GOOGLE_CALENDAR: {e}") from None


@contextlib.contextmanager
def in_one_run():
    """Every action recorded inside gets the same run_id (the trace id), which is yielded."""
    trace_id, span_id = secrets.randbits(128), secrets.randbits(64)
    context = trace.SpanContext(trace_id, span_id, is_remote=False, trace_flags=trace.TraceFlags(1))
    with trace.use_span(trace.NonRecordingSpan(context)):
        yield format(trace_id, "032x")


async def run_call(line, session, caller) -> str:
    """Dial, say the opening line, and talk until the caller or the other side hangs up.

    line: dial() → None, or why it didn't connect; converse(session, caller) → "ended" or "timed out";
    close(). Returns "completed", "dropped", "timed out", "failed: ..." or the dial's reason.
    A call whose booking was already cancelled is complete however it ended.
    """
    try:
        reason = await line.dial()
        if reason:
            return reason
        try:
            await caller.greet(session)
            how = await line.converse(session, caller)
        except Exception as e:
            # E.g. they hung up during the opening line. Report it: a booking may already be noted.
            log.warning("the call failed", exc_info=True)
            how = f"failed: {e!r}"
    finally:
        await line.close()
    if caller.notes.ended or caller.notes.cancelled:
        return "completed"
    return "dropped" if how == "ended" else how


def _run_rows(dsn, run_id):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(
            "SELECT * FROM verilays_actions WHERE run_id = %s ORDER BY created_at, action_id", (run_id,)
        ).fetchall()


def _settled(row, now):
    if row["status"] == "pending":
        return False
    return not (row["status"] == "mismatch" and row["deadline_at"] > now)  # may still turn verified


def wait_for_verdicts(dsn, run_id, every=10, sleep=time.sleep):
    """Check this run's actions every `every` seconds until each has its verdict; returns the rows.
    The worker marks a row final at its deadline, so this ends then at the latest.
    """
    while True:
        run_once(run_id=run_id)
        rows = _run_rows(dsn, run_id)
        now = datetime.datetime.now(datetime.timezone.utc)
        if all(_settled(row, now) for row in rows):
            return rows
        # Past every deadline with a row still open: the check itself is stuck (e.g. a config error).
        if all(now > row["deadline_at"] + datetime.timedelta(seconds=60) for row in rows):
            return rows
        sleep(every)


def summary(dsn, run_id, outcome, notes, email, sleep=time.sleep) -> str:
    """What the run found, as text. Verdicts only for a call that completed."""
    left_behind = []
    if notes.booked and not notes.cancelled:
        left_behind = [f"A booking for {notes.booked:%A %d %B %H:%M} under {email} may still be on their calendar."]
    if outcome != "completed":
        return "\n".join([f"The call didn't finish: {outcome}.", *left_behind])
    if notes.booked is None and notes.refused:
        return "The other side couldn't book on the call, so there is nothing to check."
    if notes.booked is None:
        return "The call ended without the other side confirming a booking, so there is nothing to check."
    if notes.already_there:
        return "\n".join([f"The test calendar already had an invite for {notes.booked:%A %d %B %H:%M} before the "
                          "call, so this booking can't be checked.", *left_behind])
    if not _run_rows(dsn, run_id):
        return "\n".join(["The other side confirmed a booking, but nothing was recorded (see the warnings above).",
                          *left_behind])
    return "\n".join([*_verdicts(wait_for_verdicts(dsn, run_id, sleep=sleep)), *left_behind])


def _verdicts(rows):
    lines = []
    for row in rows:
        start = datetime.datetime.fromisoformat(row["params"]["start"]).astimezone(TIMEZONE)
        name = ACTION_NAMES.get(row["action_type"], row["action_type"])
        lines.append(f"{name} for {start:%A %d %B %H:%M}: {row['status']}")
        detail = describe(row["status"], row["evidence"]) if row["status"] != "verified" else ""
        lines += [f"    {text}" for text in detail.splitlines()]
        if row["error"]:
            lines.append(f"    {row['error']}")
    return lines
