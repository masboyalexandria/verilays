import dataclasses
import datetime

import httplib2
import pytest
from googleapiclient.errors import HttpError

import verilays
from verilays.checks import ConfigError
from verilays.systems import google_calendar
from verilays.worker import run_once

CALENDAR_ID = "bookings@group.calendar.google.com"

# The event the booking agent wrote: 1 Dec, 09:00–10:00 Jerusalem time (07:00–08:00 UTC).
EVENT = {
    "id": "evt1",
    "status": "confirmed",
    "summary": "Intro call",
    "start": {"dateTime": "2026-12-01T09:00:00+02:00"},
    "end": {"dateTime": "2026-12-01T10:00:00+02:00"},
    "attendees": [{"email": "dana@example.com", "displayName": "Dana"}],
}
SEVEN_UTC = datetime.datetime(2026, 12, 1, 7, tzinfo=datetime.timezone.utc)


class FakeCalendar:
    """Stands in for the Calendar client. get() finds an event by id; list() returns every event,
    so the tests check Verilays's own matching, not Google's search.
    """

    def __init__(self, events, shared=True):
        self.events_by_id = {event["id"]: event for event in events}
        self.shared = shared
        self.response = None
        self.queried_calendars = []

    def events(self):
        return self

    def calendars(self):
        return FakeCalendarsResource(self.shared)

    def get(self, calendarId, eventId):
        self.queried_calendars.append(calendarId)
        if not self.shared or eventId not in self.events_by_id:
            self.response = HttpError(httplib2.Response({"status": 404}), b"Not Found")
        else:
            self.response = self.events_by_id[eventId]
        return self

    def list(self, calendarId, **query):
        self.queried_calendars.append(calendarId)
        self.response = {"items": list(self.events_by_id.values())}
        return self

    def execute(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeCalendarsResource:
    """calendars().get(): the calendar itself, which Google hides (404) when it isn't shared with the worker."""

    def __init__(self, shared):
        self.shared = shared

    def get(self, calendarId):
        return self

    def execute(self):
        if not self.shared:
            raise HttpError(httplib2.Response({"status": 404}), b"Not Found")
        return {"id": CALENDAR_ID}


def check(calendar, lookup_field=None, fields_to_compare=("start", "attendee_email")):
    return google_calendar.calendar_event_matches(calendar, CALENDAR_ID, lookup_field,
                                                  google_calendar.by_column(list(fields_to_compare)))


def by_id(*events, **compare):
    return check(FakeCalendar(events), lookup_field="event_id", **compare)


def test_event_found_by_id_with_the_same_fields_is_verified():
    params = {"start": SEVEN_UTC, "attendee_email": "Dana@Example.com"}
    assert by_id(EVENT)(params, {"event_id": "evt1"}, None).status == "verified"


def test_event_found_by_id_at_another_time_is_a_mismatch_with_the_diff():
    eight_utc = SEVEN_UTC + datetime.timedelta(hours=1)
    params = {"start": eight_utc, "attendee_email": "dana@example.com"}

    res = by_id(EVENT)(params, {"event_id": "evt1"}, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"start": {"expected": eight_utc, "got": SEVEN_UTC}}


def test_compares_title_end_and_attendee_name():
    params = {"title": "Intro call", "end": "2026-12-01 08:00:00+00:00", "attendee_name": "Noa"}
    compare = ("title", "end", "attendee_name")

    res = by_id(EVENT, fields_to_compare=compare)(params, {"event_id": "evt1"}, None)

    assert res.status == "mismatch"
    assert list(res.evidence["diff"]) == ["attendee_name"]


def test_an_argument_left_as_none_is_not_compared():
    params = {"start": SEVEN_UTC, "attendee_email": "dana@example.com", "title": None}
    compare = ("start", "attendee_email", "title")
    assert by_id(EVENT, fields_to_compare=compare)(params, {"event_id": "evt1"}, None).status == "verified"


def test_another_attendee_is_a_mismatch():
    params = {"start": SEVEN_UTC, "attendee_email": "noa@example.com"}
    assert by_id(EVENT)(params, {"event_id": "evt1"}, None).status == "mismatch"


def test_no_event_with_that_id_is_not_found():
    params = {"start": SEVEN_UTC, "attendee_email": "dana@example.com"}
    assert by_id(EVENT)(params, {"event_id": "nope"}, None).status == "not_found"


def test_a_calendar_not_shared_with_the_worker_is_a_config_error():
    params = {"start": SEVEN_UTC, "attendee_email": "dana@example.com"}
    unshared = check(FakeCalendar([EVENT], shared=False), lookup_field="event_id")
    with pytest.raises(ConfigError, match="isn't shared"):
        unshared(params, {"event_id": "evt1"}, None)


def test_a_deleted_event_is_not_found():
    deleted = {**EVENT, "status": "cancelled"}
    params = {"start": SEVEN_UTC, "attendee_email": "dana@example.com"}
    assert by_id(deleted)(params, {"event_id": "evt1"}, None).status == "not_found"


def test_without_an_id_the_event_is_found_by_start_and_attendee():
    params = {"start": "2026-12-01 07:00:00+00:00", "attendee_email": "dana@example.com"}
    assert check(FakeCalendar([EVENT]))(params, None, None).status == "verified"


@pytest.mark.parametrize("params", [
    {"start": SEVEN_UTC + datetime.timedelta(hours=1), "attendee_email": "dana@example.com"},
    {"start": SEVEN_UTC, "attendee_email": "noa@example.com"},
])
def test_without_an_id_another_time_or_attendee_is_not_found(params):
    assert check(FakeCalendar([EVENT]))(params, None, None).status == "not_found"


def test_without_an_id_two_matching_events_are_ambiguous():
    twin = {**EVENT, "id": "evt2"}
    params = {"start": SEVEN_UTC, "attendee_email": "dana@example.com"}
    assert check(FakeCalendar([EVENT, twin]))(params, None, None).status == "ambiguous"


@pytest.mark.parametrize("bad", [
    {"fields_to_compare": ["phone"]},                      # not an event field
    {"fields_to_compare": ["title"]},                      # no lookup_field and no start + attendee_email
    {"fields_to_compare": "start", "lookup_field": 42},    # lookup_field isn't a str
    {"fields_to_compare": "start", "lookup_field": "event_id", "calendar": "sales", "instance": "sales"},
])
def test_a_bad_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.google_calendar(**bad)
    def book_meeting(start, phone=None, title=None):
        return {"event_id": "evt1"}

    assert book_meeting(SEVEN_UTC) == {"event_id": "evt1"}
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def test_saves_only_the_checked_arguments_and_the_event_id(db):
    @verilays.action.google_calendar(lookup_field="event_id", fields_to_compare={"start": "start_time"})
    def book_meeting(start_time, phone):
        return {"event_id": "evt1", "meet_link": "https://meet.example/secret"}

    book_meeting(SEVEN_UTC, "0549953532")

    row = db.execute("SELECT action_type, params, result FROM verilays_actions").fetchone()
    assert row["action_type"] == "book_meeting"
    assert row["params"] == {"start_time": "2026-12-01 07:00:00+00:00"}
    assert row["result"] == {"event_id": "evt1"}


def test_worker_verifies_a_booking_in_the_named_calendar(db, monkeypatch):
    calendar = FakeCalendar([EVENT])
    monkeypatch.setattr(google_calendar, "_service", lambda: calendar)
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR_SUPPORT", CALENDAR_ID)

    @verilays.action.google_calendar(calendar="support", lookup_field="event_id",
                                     fields_to_compare=["start", "attendee_email"])
    def book_meeting(start, attendee_email):
        return {"event_id": "evt1"}

    book_meeting(SEVEN_UTC, "dana@example.com")
    run_once()

    assert db.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"
    assert calendar.queried_calendars == [CALENDAR_ID]


def test_no_calendar_id_set_is_a_config_error(monkeypatch):
    monkeypatch.delenv("VERILAYS_GOOGLE_CALENDAR", raising=False)
    saved = {"calendar": None, "lookup_field": "event_id", "fields_to_compare": {"start": "start"}}
    with pytest.raises(ConfigError):
        google_calendar.GoogleCalendar().verify_from_saved(saved, {})


def calendars_read(monkeypatch, saved_check):
    """The calendar ids the worker connects with for one saved check: each variable holds its own name."""
    for env in ("VERILAYS_GOOGLE_CALENDAR", "VERILAYS_GOOGLE_CALENDAR_SALES", "SALES_CALENDAR_ID"):
        monkeypatch.setenv(env, env)
    calendar_ids = []
    monkeypatch.setattr(google_calendar.GoogleCalendar, "connect", lambda self, value, env: calendar_ids.append(value))
    google_calendar.GoogleCalendar().verify_from_saved(saved_check, {})
    return calendar_ids


@pytest.mark.parametrize("names, calendar_id", [
    ({}, "VERILAYS_GOOGLE_CALENDAR"),
    ({"instance": "sales"}, "VERILAYS_GOOGLE_CALENDAR_SALES"),
    ({"calendar": "sales"}, "VERILAYS_GOOGLE_CALENDAR_SALES"),
    ({"env_var": "SALES_CALENDAR_ID"}, "SALES_CALENDAR_ID"),
])
def test_the_worker_reads_the_calendar_the_decorator_names(monkeypatch, names, calendar_id):
    check = google_calendar.GoogleCalendarCheck(**names, fields_to_compare=["start", "attendee_email"])

    assert calendars_read(monkeypatch, dataclasses.asdict(check)) == [calendar_id]


def test_a_row_saved_with_calendar_reads_that_calendars_id(monkeypatch):
    saved = {"calendar": "sales", "lookup_field": "event_id", "fields_to_compare": {"start": "start"}}

    assert calendars_read(monkeypatch, saved) == ["VERILAYS_GOOGLE_CALENDAR_SALES"]


def test_the_same_meeting_twice_is_a_duplicate_of_the_first(db, monkeypatch):
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar([EVENT, {**EVENT, "id": "evt2"}]))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)
    event_ids = iter(["evt1", "evt2"])

    @verilays.action.google_calendar(lookup_field="event_id", fields_to_compare=["start", "attendee_email"])
    def book_meeting(start, attendee_email):
        return {"event_id": next(event_ids)}

    book_meeting(SEVEN_UTC, "dana@example.com")
    book_meeting(SEVEN_UTC, "dana@example.com")  # the agent retries
    run_once()

    first, second = db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    assert first["duplicate_of"] is None
    assert second["duplicate_of"] == first["action_id"]
