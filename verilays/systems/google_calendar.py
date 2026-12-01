import functools
import os
from dataclasses import dataclass, fields
from datetime import datetime, timedelta

import google.auth
import google_auth_httplib2
import httplib2
from google.auth.exceptions import DefaultCredentialsError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value

VERILAYS_GOOGLE_CALENDAR_ENV = "VERILAYS_GOOGLE_CALENDAR"
# Read-only: Google refuses any write made with these credentials.
SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
# The event fields a check can compare.
EVENT_FIELDS = ("start", "end", "title", "attendee_email", "attendee_name")
# A check is one lookup, normally well under a second; past this Google is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5


@dataclass(kw_only=True)
class GoogleCalendarCheck:
    """What action.google_calendar saves in the action's `check`, and what the worker reads back."""
    calendar: str | None = None
    lookup_field: str | None = None
    fields_to_compare: list | dict
    exists: bool = True
    count_cancelled: bool = False
    duplicate_window: str | None = None
    duplicate_fields: list | None = None

    def __post_init__(self):
        # Type hints only warn in the editor; this makes a wrong type fail when the tool's file loads.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {f.type}, got {value!r}")
        # Saved and read back as {event field: argument}, whichever form was passed.
        self.fields_to_compare = by_column(self.fields_to_compare)
        for field, argument in self.fields_to_compare.items():
            if field not in EVENT_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; an event has {', '.join(EVENT_FIELDS)}")
            if not isinstance(argument, str):
                raise TypeError(f"argument names must be str, got {field!r}: {argument!r}")
        # Duplicate detection is off unless one of the two is set; the other takes its default.
        if self.duplicate_window is not None or self.duplicate_fields is not None:
            if not self.exists:
                raise ValueError("a cancel doesn't create anything, so exists=False has no duplicates")
            if self.duplicate_window is None:
                self.duplicate_window = "1m"
            if self.duplicate_fields is None:
                self.duplicate_fields = list(self.fields_to_compare)
            unknown = [field for field in self.duplicate_fields if field not in self.fields_to_compare]
            if unknown or not self.duplicate_fields:
                raise ValueError(f"duplicate_fields must name some of fields_to_compare, got {self.duplicate_fields!r}")
        if self.count_cancelled and not self.exists:
            raise ValueError("count_cancelled asks whether an event was created; it can't be used with exists=False")
        if self.lookup_field is None and not {"start", "attendee_email"} <= self.fields_to_compare.keys():
            raise ValueError("without lookup_field, fields_to_compare needs start and attendee_email to find the event")

    @classmethod
    def from_saved(cls, saved):
        """Older rows miss newer keys (the defaults fill them); a newer Verilays's extra keys are dropped."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})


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


def _get_event(service, calendar_id, event_id, count_cancelled=False):
    """The event with this id, or None when it doesn't exist or (unless count_cancelled) was deleted."""
    try:
        event = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
    except HttpError as e:
        if e.resp.status in (404, 410):
            return None
        raise
    # get() still returns a deleted event, marked cancelled.
    if event.get("status") == "cancelled" and not count_cancelled:
        return None
    return event


def _find_events(service, calendar_id, start, attendee_email, count_cancelled=False):
    """The live events that start at `start` and have this attendee.

    With count_cancelled and no live one, the first cancelled match: it was still created.
    A deleted event Google kept only the id of can't be matched here.
    """
    start = _as_datetime(start)
    # timeMax is exclusive, so this window holds events starting at `start`, plus longer ones already running.
    items = service.events().list(
        calendarId=calendar_id,
        timeMin=start.isoformat(),
        timeMax=(start + timedelta(seconds=1)).isoformat(),
        singleEvents=True,
        showDeleted=count_cancelled,
    ).execute().get("items", [])

    live, cancelled = [], []
    for event in items:
        if "start" in event and _event_time(event["start"]) == start and _attendee(event, email=attendee_email):
            (cancelled if event.get("status") == "cancelled" else live).append(event)
    return live or cancelled[:1]


def calendar_event_matches(service, calendar_id, lookup_field, fields_to_compare, exists=True,
                           count_cancelled=False):
    """Check that exactly one event in the calendar matches and has the `fields_to_compare` values.

    lookup_field: "event_id" reads the event with id result["event_id"] (or params["event_id"]).
    Without it, the event is the one at the `start` argument's time with the `attendee_email` argument
    as an attendee; a booking at the wrong time is then not_found, not mismatch.
    fields_to_compare: {event field: argument}, the fields in EVENT_FIELDS.
    exists=False: for a cancel tool. Verified once no live event is found; while one is still there
    the action stays pending until the deadline, then the worker marks it mismatch.
    count_cancelled=True: for "was it created?", so an event cancelled since still counts. Google
    guarantees a deleted event keeps only its id, except on the organizer's calendar: when nothing
    else is left, it's found by id but its fields aren't compared (evidence: not_compared).
    """
    def check(params, result, row):
        if lookup_field is not None:
            event_id = lookup_value(params, result, lookup_field)
            key = {"event_id": event_id}
            event = _get_event(service, calendar_id, event_id, count_cancelled)
            events = [event] if event is not None else []
        else:
            start = params[fields_to_compare["start"]]
            attendee_email = params[fields_to_compare["attendee_email"]]
            key = {"start": start, "attendee_email": attendee_email}
            events = _find_events(service, calendar_id, start, attendee_email, count_cancelled)

        if not exists:
            return CheckResult.not_found(key=key, still_exists=True) if events else CheckResult.verified(key=key)
        if not events:
            return CheckResult.not_found(key=key)
        if len(events) > 1:
            return CheckResult.ambiguous(key=key, events=len(events))
        [event] = events
        cancelled = {"cancelled": True} if event.get("status") == "cancelled" else {}
        if "start" not in event:  # a deleted event that kept only its id
            return CheckResult.verified(key=key, **cancelled, not_compared=sorted(fields_to_compare))
        diff = _compare(event, fields_to_compare, params)
        if diff:
            return CheckResult.mismatch(key=key, diff=diff, **cancelled)
        return CheckResult.verified(key=key, **cancelled)

    return check


@functools.cache
def _service():
    """The Calendar client, built once on first use from GOOGLE_APPLICATION_CREDENTIALS (a service account's key file)."""
    try:
        credentials, _ = google.auth.default(scopes=SCOPES)
    except DefaultCredentialsError as e:
        raise ConfigError(f"no Google credentials; set GOOGLE_APPLICATION_CREDENTIALS to the service account's key file ({e})")
    http = google_auth_httplib2.AuthorizedHttp(credentials, http=httplib2.Http(timeout=CHECK_TIMEOUT_SECONDS))
    return build("calendar", "v3", http=http)


def duplicate_identity(saved_check):
    """(the arguments that make two calls the same booking, the window), or None when duplicates are off.
    Values are compared as the tool passed them, so the same moment written in two time zones differs.
    """
    check = GoogleCalendarCheck.from_saved(saved_check)
    if check.duplicate_window is None:
        return None
    return [check.fields_to_compare[field] for field in check.duplicate_fields], check.duplicate_window


def verify_from_saved(saved_check, connections):
    """The worker's entry: the saved GoogleCalendarCheck → a verify function on the calendar in VERILAYS_GOOGLE_CALENDAR."""
    check = GoogleCalendarCheck.from_saved(saved_check)
    # calendar names one of several calendars; without it, the one calendar is in VERILAYS_GOOGLE_CALENDAR.
    env = VERILAYS_GOOGLE_CALENDAR_ENV
    if check.calendar is not None:
        calendar_name = check.calendar.upper()
        env = f"{VERILAYS_GOOGLE_CALENDAR_ENV}_{calendar_name}"

    if env not in os.environ:
        raise ConfigError(f"{env} is not set; set it to the id of the calendar to check")
    calendar_id = os.environ[env]

    return calendar_event_matches(_service(), calendar_id, check.lookup_field, check.fields_to_compare, check.exists,
                                  check.count_cancelled)
