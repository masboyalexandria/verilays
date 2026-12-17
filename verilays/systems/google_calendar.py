from dataclasses import dataclass
from datetime import datetime, timedelta

import google.auth
import google_auth_httplib2
import httplib2
from google.auth.exceptions import DefaultCredentialsError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value
from verilays.systems.base import System, SystemCheck

VERILAYS_GOOGLE_CALENDAR_ENV = "VERILAYS_GOOGLE_CALENDAR"
# Read-only: Google refuses any write made with these credentials.
SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
# The event fields a check can compare.
EVENT_FIELDS = ("start", "end", "title", "attendee_email", "attendee_name")
# A check is one lookup, normally well under a second; past this Google is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5


@dataclass(kw_only=True)
class GoogleCalendarCheck(SystemCheck):
    """What action.google_calendar saves in the action's `check`, and what the worker reads back.

    lookup_field is optional: without it the event is found by its start and attendee email.
    calendar is the old name of instance. Both names are saved with the same value,
    so a worker from before instance still reads the row.
    """
    lookup_field: str | dict | None = None
    calendar: str | None = None

    def __post_init__(self):
        if self.calendar is not None and self.instance is not None:
            raise ValueError("pass calendar or instance, not both; calendar is the old name of instance")
        if self.calendar is not None:
            self.instance = self.calendar
        super().__post_init__()
        self.calendar = self.instance
        for field in self.fields_to_compare:
            if field not in EVENT_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; an event has {', '.join(EVENT_FIELDS)}")
        if self.lookup_field is None and not {"start", "attendee_email"} <= self.fields_to_compare.keys():
            raise ValueError("without lookup_field, fields_to_compare needs start and attendee_email to find the event")

    @classmethod
    def from_saved(cls, saved):
        """A row saved with both names reads the new one; a row from before instance has only calendar."""
        saved = dict(saved)
        if "instance" in saved:
            saved.pop("calendar", None)
        return super().from_saved(saved)


def _as_datetime(value):
    """A datetime, or its text as the action store saves it ("2026-12-01 07:00:00+00:00")."""
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _event_time(event_time):
    """An event's start or end as a datetime. A timed event has 'dateTime'; an all-day event only has 'date'."""
    value = event_time.get("dateTime") or event_time.get("date")
    return datetime.fromisoformat(value)


def _attendee(event, email=None, name=None):
    """The event's attendee with this email (any case), or with this name when no email is given; {} when none."""
    for attendee in event.get("attendees", []):
        if email is not None and attendee.get("email", "").lower() == email.lower():
            return attendee
        if email is None and name is not None and attendee.get("displayName") == name:
            return attendee
    return {}


def _same(field, expected, got):
    if got is None:
        return False
    if field in ("start", "end"):
        # Compared as moments: 07:00 UTC is 09:00+02:00.
        # shortcut: an expected time without a timezone never matches; read it in the calendar's zone if agents send those.
        return _as_datetime(expected) == got
    if field == "attendee_email":
        return expected.lower() == got.lower()
    return expected == got


def _compare(event, fields_to_compare, params):
    """{field: {"expected", "got"}} for each compared field the event has differently.
    An argument left as None isn't compared.
    """
    expected = {}
    for field, argument in fields_to_compare.items():
        if params[argument] is not None:
            expected[field] = params[argument]

    attendee = _attendee(event, email=expected.get("attendee_email"), name=expected.get("attendee_name"))
    got = {
        "start": _event_time(event["start"]),
        "end": _event_time(event["end"]),
        "title": event.get("summary"),
        "attendee_email": attendee.get("email"),
        "attendee_name": attendee.get("displayName"),
    }
    diff = {}
    for field, value in expected.items():
        if not _same(field, value, got[field]):
            diff[field] = {"expected": value, "got": got[field]}
    return diff


def _check_calendar_is_shared(service, calendar_id):
    """Google answers 404 for an event on a calendar the worker can't see; that's the setting, not the agent."""
    try:
        service.calendars().get(calendarId=calendar_id).execute()
    except HttpError as e:
        if e.resp.status == 404:
            raise ConfigError(f"calendar {calendar_id} isn't shared with the worker's service account; "
                              f"share it with that account (read-only is enough)") from None
        raise


def _get_event(service, calendar_id, event_id):
    """The event with this id, or None when it doesn't exist or was deleted."""
    try:
        event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    except HttpError as e:
        if e.resp.status == 404:
            _check_calendar_is_shared(service, calendar_id)
        if e.resp.status in (404, 410):
            return None
        raise
    # get() still returns a deleted event, marked cancelled.
    if event.get("status") == "cancelled":
        return None
    return event


def _find_events(service, calendar_id, start, attendee_email):
    """The events that start at `start` and have this attendee."""
    start = _as_datetime(start)
    # timeMax is exclusive, so this window holds events starting at `start`, plus longer ones already running.
    items = service.events().list(
        calendarId=calendar_id,
        timeMin=start.isoformat(),
        timeMax=(start + timedelta(seconds=1)).isoformat(),
        singleEvents=True,
    ).execute().get("items", [])

    matches = []
    for event in items:
        if _event_time(event["start"]) == start and _attendee(event, email=attendee_email):
            matches.append(event)
    return matches


def calendar_event_matches(service, calendar_id, lookup_field: str | dict | None, fields_to_compare):
    """Check that exactly one event in the calendar matches and has the `fields_to_compare` values.

    lookup_field: "event_id" reads the event with id result["event_id"] (or params["event_id"]);
    {"event_id": "booking_id"} reads it from result["booking_id"].
    Without it, the event is the one at the `start` argument's time with the `attendee_email` argument
    as an attendee; a booking at the wrong time is then not_found, not mismatch.
    fields_to_compare: {event field: argument}, the fields in EVENT_FIELDS.
    """
    def check(params, result, row):
        if lookup_field is not None:
            [(_, lookup_name)] = by_column(lookup_field).items()
            event_id = lookup_value(params, result, lookup_name)
            key = {"event_id": event_id}
            event = _get_event(service, calendar_id, event_id)
            events = [event] if event is not None else []
        else:
            start = params[fields_to_compare["start"]]
            attendee_email = params[fields_to_compare["attendee_email"]]
            key = {"start": start, "attendee_email": attendee_email}
            events = _find_events(service, calendar_id, start, attendee_email)

        if not events:
            return CheckResult.not_found(key=key)
        if len(events) > 1:
            return CheckResult.ambiguous(key=key, events=len(events))
        diff = _compare(events[0], fields_to_compare, params)
        if diff:
            return CheckResult.mismatch(key=key, diff=diff)
        return CheckResult.verified(key=key)

    return check


def _service():
    """The Calendar client, built from GOOGLE_APPLICATION_CREDENTIALS (a service account's key file)."""
    try:
        credentials, _ = google.auth.default(scopes=SCOPES)
    except DefaultCredentialsError as e:
        raise ConfigError(f"no Google credentials; set GOOGLE_APPLICATION_CREDENTIALS to the service account's key file ({e})")
    http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=CHECK_TIMEOUT_SECONDS))
    return build("calendar", "v3", http=http)


class GoogleCalendar(System):
    env_prefix = VERILAYS_GOOGLE_CALENDAR_ENV
    check_class = GoogleCalendarCheck

    def connect(self, value, env):
        """The Calendar client and the calendar id in `value`; the credentials come from GOOGLE_APPLICATION_CREDENTIALS."""
        return _service(), value

    def check(self, client, check, params, result, row):
        service, calendar_id = client
        check_event = calendar_event_matches(service, calendar_id, check.lookup_field, check.fields_to_compare)
        return check_event(params, result, row)
