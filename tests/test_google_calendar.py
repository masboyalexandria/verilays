import datetime

import httplib2
import pytest
from googleapiclient.errors import HttpError

import verilays
from tests.conftest import DSN
from verilays.checks import ConfigError
from verilays.report import report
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

    def __init__(self, events):
        self.events_by_id = {event["id"]: event for event in events}
        self.response = None
        self.queried_calendars = []

    def events(self):
        return self

    def get(self, calendarId, eventId):
        self.queried_calendars.append(calendarId)
        if eventId not in self.events_by_id:
            self.response = HttpError(httplib2.Response({"status": 404}), b"Not Found")
        else:
            self.response = self.events_by_id[eventId]
        return self

    def list(self, calendarId, **query):
        self.queried_calendars.append(calendarId)
        # Like Google, deleted events are listed only with showDeleted.
        items = [e for e in self.events_by_id.values() if query.get("showDeleted") or e.get("status") != "cancelled"]
        self.response = {"items": items}
        return self

    def execute(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def check(calendar, lookup_field=None, fields_to_compare=("start", "attendee_email"), **options):
    return google_calendar.calendar_event_matches(calendar, CALENDAR_ID, lookup_field,
                                                  google_calendar.by_column(list(fields_to_compare)), **options)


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
        google_calendar.verify_from_saved(saved, {})


PAST_DEADLINE = datetime.datetime(2100, 1, 1, tzinfo=datetime.timezone.utc)
DANA_AT_SEVEN = {"start": "2026-12-01 07:00:00+00:00", "attendee_email": "dana@example.com"}
CANCELLED = {**EVENT, "status": "cancelled"}


# --- exists=False: a cancel tool ---

@pytest.mark.parametrize("events", [[], [CANCELLED]], ids=["gone", "cancelled"])
def test_exists_false_is_verified_once_no_live_event_matches(events):
    assert check(FakeCalendar(events), exists=False)(DANA_AT_SEVEN, None, None).status == "verified"
    assert check(FakeCalendar(events), "event_id", (), exists=False)({}, {"event_id": "evt1"}, None).status == "verified"


def test_exists_false_with_a_live_event_says_it_still_exists():
    for res in (check(FakeCalendar([EVENT]), exists=False)(DANA_AT_SEVEN, None, None),
                check(FakeCalendar([EVENT]), "event_id", (), exists=False)({}, {"event_id": "evt1"}, None)):
        assert (res.status, res.evidence["still_exists"]) == ("not_found", True)


def test_exists_false_with_two_live_matches_still_says_it_exists():
    twin = {**EVENT, "id": "evt2"}
    res = check(FakeCalendar([EVENT, twin]), exists=False)(DANA_AT_SEVEN, None, None)
    assert (res.status, res.evidence["still_exists"]) == ("not_found", True)


def test_an_event_still_there_at_the_deadline_makes_the_cancel_a_mismatch(db, monkeypatch):
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar([EVENT]))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)

    @verilays.action.google_calendar(lookup_field="event_id", exists=False)
    def cancel_meeting(event_id):
        return {"ok": True}

    cancel_meeting("evt1")
    run_once()
    assert db.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "pending"
    run_once(now=PAST_DEADLINE)

    row = db.execute("SELECT status, evidence, params FROM verilays_actions").fetchone()
    assert (row["status"], row["evidence"]["still_exists"], row["params"]) == ("mismatch", True, {"event_id": "evt1"})


def test_a_cancel_is_verified_once_the_event_is_cancelled(db, monkeypatch):
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar([CANCELLED]))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)

    @verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], exists=False)
    def cancel_meeting(start, attendee_email):
        return {"ok": True}

    cancel_meeting(SEVEN_UTC, "dana@example.com")
    run_once()

    assert db.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"


@pytest.mark.parametrize("bad", [{"exists": "no"}, {"exists": False}], ids=["not a bool", "nothing to look it up by"])
def test_a_bad_exists_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.google_calendar(**bad)
    def cancel_meeting(event_id):
        return {"ok": True}

    assert cancel_meeting("evt1") == {"ok": True}
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


# --- count_cancelled=True: "was it created?", even if cancelled since ---

# What Google may keep of a deleted event on a guest's calendar: the id and little else.
STRIPPED = {"id": "evt1", "status": "cancelled"}


def test_a_cancelled_event_still_counts_when_asked_to():
    by_start = check(FakeCalendar([CANCELLED]), count_cancelled=True)(DANA_AT_SEVEN, None, None)
    by_event_id = check(FakeCalendar([CANCELLED]), "event_id", count_cancelled=True)(DANA_AT_SEVEN, {"event_id": "evt1"}, None)

    assert (by_start.status, by_event_id.status) == ("verified", "verified")
    assert by_start.evidence["cancelled"] is True


def test_without_the_option_a_cancelled_event_is_still_not_found():
    assert check(FakeCalendar([CANCELLED]))(DANA_AT_SEVEN, None, None).status == "not_found"


def test_a_cancelled_event_with_the_wrong_values_is_a_mismatch():
    params = {**DANA_AT_SEVEN, "title": "Another visit"}
    res = check(FakeCalendar([CANCELLED]), fields_to_compare=("start", "attendee_email", "title"),
                count_cancelled=True)(params, None, None)
    assert (res.status, list(res.evidence["diff"])) == ("mismatch", ["title"])


def test_a_live_event_wins_over_cancelled_ones():
    old = {**CANCELLED, "id": "old"}
    res = check(FakeCalendar([old, EVENT]), count_cancelled=True)(DANA_AT_SEVEN, None, None)
    assert (res.status, res.evidence.get("cancelled")) == ("verified", None)


def test_two_cancelled_matches_are_not_ambiguous():
    twin = {**CANCELLED, "id": "evt2"}
    assert check(FakeCalendar([CANCELLED, twin]), count_cancelled=True)(DANA_AT_SEVEN, None, None).status == "verified"


def test_a_cancelled_event_with_only_its_id_counts_and_says_nothing_was_compared():
    res = check(FakeCalendar([STRIPPED]), "event_id", count_cancelled=True)(DANA_AT_SEVEN, {"event_id": "evt1"}, None)
    assert res.status == "verified"
    assert res.evidence["not_compared"] == ["attendee_email", "start"]


def test_a_cancelled_event_with_only_its_id_cant_be_found_by_start():
    assert check(FakeCalendar([STRIPPED]), count_cancelled=True)(DANA_AT_SEVEN, None, None).status == "not_found"


def test_a_booking_cancelled_after_it_was_verified_stays_verified(db, monkeypatch):
    events = [EVENT]
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar(events))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)

    @verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], count_cancelled=True,
                                     deadline="1h")
    def book_meeting(start, attendee_email):
        return {}

    book_meeting(SEVEN_UTC, "dana@example.com")
    run_once()
    events[:] = [CANCELLED]
    run_once()

    assert db.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"


@pytest.mark.parametrize("bad", [{"count_cancelled": "yes"}, {"count_cancelled": True, "exists": False}],
                         ids=["not a bool", "makes no sense for a cancel"])
def test_a_bad_count_cancelled_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.google_calendar(lookup_field="event_id", **bad)
    def book_meeting(event_id):
        return {"ok": True}

    assert book_meeting("evt1") == {"ok": True}
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


# --- duplicates: two bookings in one slot ---

NOA = {**EVENT, "id": "evt2", "attendees": [{"email": "noa@example.com"}]}


def book(db, monkeypatch, *calls, gap=datetime.timedelta(), **options):
    """Book each (start, attendee_email) with a calendar tool built from `options`, the calendar holding Dana's and
    Noa's events at 07:00; every row but the last is moved `gap` earlier. Returns the rows after one pass.
    """
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar([EVENT, NOA]))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)

    @verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], **options)
    def book_meeting(start, attendee_email):
        return {}

    for start, attendee_email in calls:
        book_meeting(start, attendee_email)
    db.execute("UPDATE verilays_actions SET created_at = created_at - %s WHERE created_at < "
               "(SELECT max(created_at) FROM verilays_actions)", (gap,))
    run_once()
    return db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()


def test_two_people_in_one_slot_are_a_duplicate_when_the_slot_is_what_counts(db, monkeypatch):
    first, second = book(db, monkeypatch, (SEVEN_UTC, "dana@example.com"), (SEVEN_UTC, "noa@example.com"),
                         duplicate_fields=["start"])

    assert (first["status"], second["status"]) == ("verified", "verified")
    assert (first["duplicate_of"], second["duplicate_of"]) == (None, first["action_id"])
    assert "duplicate    " in report(DSN)


def test_with_only_a_window_every_compared_field_must_match(db, monkeypatch):
    rows = book(db, monkeypatch, (SEVEN_UTC, "dana@example.com"), (SEVEN_UTC, "noa@example.com"),
                (SEVEN_UTC, "dana@example.com"), duplicate_window="5m")

    assert [row["duplicate_of"] for row in rows] == [None, None, rows[0]["action_id"]]


def test_another_slot_is_not_a_duplicate(db, monkeypatch):
    rows = book(db, monkeypatch, (SEVEN_UTC, "dana@example.com"),
                (SEVEN_UTC + datetime.timedelta(hours=1), "noa@example.com"), duplicate_fields=["start"])
    assert [row["duplicate_of"] for row in rows] == [None, None]


def test_outside_the_window_is_not_a_duplicate(db, monkeypatch):
    rows = book(db, monkeypatch, (SEVEN_UTC, "dana@example.com"), (SEVEN_UTC, "noa@example.com"),
                gap=datetime.timedelta(minutes=2), duplicate_fields=["start"])
    assert rows[1]["duplicate_of"] is None


def test_calendar_actions_without_duplicate_options_are_never_duplicates(db, monkeypatch):
    rows = book(db, monkeypatch, (SEVEN_UTC, "dana@example.com"), (SEVEN_UTC, "dana@example.com"))
    assert [row["duplicate_of"] for row in rows] == [None, None]


@pytest.mark.parametrize("bad", [
    {"duplicate_fields": ["title"]},                 # not one of fields_to_compare
    {"duplicate_fields": []},
    {"duplicate_fields": "start"},
    {"duplicate_window": "soon"},
    {"duplicate_window": "5m", "exists": False},     # a cancel doesn't book anything
], ids=["not compared", "empty", "not a list", "bad window", "with exists=False"])
def test_a_bad_duplicate_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], **bad)
    def book_meeting(start, attendee_email):
        return {"ok": True}

    assert book_meeting(SEVEN_UTC, "dana@example.com") == {"ok": True}
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def test_a_call_missing_a_duplicate_field_doesnt_stop_the_pass(db, monkeypatch):
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar([EVENT]))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)

    # A LangGraph node whose state has no "title" this time.
    @verilays.langgraph.google_calendar(fields_to_compare=["start", "attendee_email", "title"],
                                        duplicate_fields=["title"])
    def book_meeting(state):
        return {}

    book_meeting({"start": SEVEN_UTC, "attendee_email": "dana@example.com"})
    book_meeting({"start": SEVEN_UTC, "attendee_email": "dana@example.com", "title": "Intro call"})
    run_once()

    rows = db.execute("SELECT status, duplicate_of FROM verilays_actions ORDER BY created_at").fetchall()
    assert rows[1] == {"status": "verified", "duplicate_of": None}
