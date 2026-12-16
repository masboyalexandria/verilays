import datetime
import json
import os
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from verilays.checks import CHECKER_VERSION, CheckResult, ConfigError, DatabaseDown, by_column, lookup_value, result_for_diff
from verilays.systems.base import System, SystemCheck

VERILAYS_MEWS_ENV = "VERILAYS_MEWS"
CLIENT_TOKEN_ENV = "VERILAYS_MEWS_CLIENT_TOKEN"
URL_ENV = "VERILAYS_MEWS_URL"
DEFAULT_URL = "https://api.mews.com"
# Mews asks every call to name the integration making it.
CLIENT = f"Verilays {CHECKER_VERSION}"
# A check is one lookup by id, normally well under a second; past this Mews is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5

# The reservation fields a check can compare, and the Mews field each one reads.
# arrival and departure are dates in the hotel's time zone; guests is the total of PersonCounts.
RESERVATION_FIELDS = {
    "arrival": "ScheduledStartUtc",
    "departure": "ScheduledEndUtc",
    "room_category_id": "RequestedResourceCategoryId",
    "rate_id": "RateId",
    "guest_id": "AccountId",
    "guests": "PersonCounts",
    "state": "State",
}
# Every state a reservation can be in; expected_state must be one of these.
RESERVATION_STATES = ("Inquired", "Requested", "Optional", "Confirmed", "Started", "Processed", "Canceled")
_IDS = ("room_category_id", "rate_id", "guest_id")


@dataclass(kw_only=True)
class MewsCheck(SystemCheck):
    """What action.mews saves in the action's `check`, and what the worker reads back.

    hotel is the old name of instance. Both names are saved with the same value,
    so a worker from before instance still reads the row.
    """
    hotel: str | None = None
    expected_state: str = "Confirmed"
    duplicate_window: str = "1m"

    def __post_init__(self):
        if self.hotel is not None and self.instance is not None:
            raise ValueError("pass hotel or instance, not both; hotel is the old name of instance")
        if self.hotel is not None:
            self.instance = self.hotel
        super().__post_init__()
        self.hotel = self.instance
        for field in self.fields_to_compare:
            if field not in RESERVATION_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; a reservation has {', '.join(RESERVATION_FIELDS)}")
        if "state" in self.optional_fields:
            # The state is always checked (a canceled reservation must not verify);
            # demoting it would verify exactly that.
            raise ValueError("state is always checked and cannot be in optional_fields")
        if self.expected_state not in RESERVATION_STATES:
            raise ValueError(f"expected_state is {self.expected_state!r}; a reservation is one of {', '.join(RESERVATION_STATES)}")

    @classmethod
    def from_saved(cls, saved):
        """A row saved with both names reads the new one; a row from before instance has only hotel."""
        saved = dict(saved)
        if "instance" in saved:
            saved.pop("hotel", None)
        return super().from_saved(saved)


def _as_date(value, tz):
    """"2027-02-12", a date, or a datetime (an aware one is read in the hotel's time zone) → a date, or None."""
    if isinstance(value, datetime.datetime):
        return value.astimezone(tz).date() if value.tzinfo else value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        try:
            return _as_date(datetime.datetime.fromisoformat(value), tz)
        except ValueError:
            return None
    return None


def _got(reservation, field, tz):
    """The reservation's value for a field, as the agent would pass it."""
    value = reservation.get(RESERVATION_FIELDS[field])
    if value is None:
        return None
    if field in ("arrival", "departure"):
        # Mews stores the stay's start and end in UTC; the night the guest booked is the date at the hotel.
        return _as_date(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")), tz).isoformat()
    if field == "guests":
        return sum(count["Count"] for count in value)
    return value


def _same(field, expected, got, tz):
    if got is None:
        return False
    if field in ("arrival", "departure"):
        date = _as_date(expected, tz)
        return date is not None and date.isoformat() == got
    if field in _IDS:
        # Mews writes ids in lowercase; an agent passing the same id in uppercase means the same record.
        return str(expected).lower() == str(got).lower()
    return expected == got


def _shown(field, expected):
    """The expected value as the diff shows it: a date argument as "2027-02-12", the rest as passed."""
    if field in ("arrival", "departure") and isinstance(expected, datetime.date):
        return expected.isoformat()
    return expected


def _compare(reservation, fields_to_compare, expected_state, params, tz):
    """{field: {"expected", "got"}} for each compared field the reservation has differently.
    An argument left as None isn't compared. The state is always compared: against its argument
    when fields_to_compare names one, else against expected_state, so a canceled reservation
    never reads as verified just because its dates are right.
    """
    expected = {}
    for field, argument in fields_to_compare.items():
        if params[argument] is not None:
            expected[field] = params[argument]
    if "state" not in expected:
        expected["state"] = expected_state

    diff = {}
    for field, value in expected.items():
        got = _got(reservation, field, tz)
        if not _same(field, value, got, tz):
            diff[field] = {"expected": _shown(field, value), "got": got}
    return diff


def reservation_matches(fetch, time_zone, lookup_field: str | dict, fields_to_compare, expected_state="Confirmed",
                        optional_fields=()):
    """Check that the reservation the tool named has the `fields_to_compare` values.

    fetch: reservation id → the reservation as Mews returns it, or None when Mews has no such id.
    time_zone: () → the hotel's ZoneInfo, the time zone arrival and departure are read in.
    lookup_field: "reservation_id" reads the id from result["reservation_id"] (or params);
    {"reservation_id": "booking_id"} reads it from result["booking_id"].
    fields_to_compare: {reservation field: argument}, the fields in RESERVATION_FIELDS.
    """

    def check(params, result, row):
        [(_, lookup_name)] = by_column(lookup_field).items()
        reservation_id = lookup_value(params, result, lookup_name)
        key = {"reservation_id": reservation_id}
        try:
            uuid.UUID(str(reservation_id))
        except ValueError:
            # Every Mews id is a GUID, so nothing else names a reservation (Mews answers it with a 400).
            return CheckResult.not_found(key=key)
        reservation = fetch(str(reservation_id))
        if reservation is None:
            return CheckResult.not_found(key=key)
        diff = _compare(reservation, fields_to_compare, expected_state, params, time_zone())
        evidence = {"key": key}
        if "state" in diff and reservation.get("CancellationReason"):
            evidence["cancellation_reason"] = reservation["CancellationReason"]
        return result_for_diff(diff, optional_fields, **evidence)

    return check


class MewsClient:
    """The two read calls the check makes, on one hotel's tokens. The worker keeps one per pass
    in `connections`, so the hotel's time zone is read once per pass. Nothing stays open between calls.

    The tokens go in the request body, never in a URL or an error message.
    """

    def __init__(self, url, client_token, access_token, env):
        self.url = url.rstrip("/")
        self.env = env
        self._tokens = {"ClientToken": client_token, "AccessToken": access_token, "Client": CLIENT}
        self._time_zone = None

    def _post(self, path, body):
        request = urllib.request.Request(
            f"{self.url}/api/connector/v1/{path}", data=json.dumps({**self._tokens, **body}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise ConfigError(f"Mews rejected the tokens in {CLIENT_TOKEN_ENV} and {self.env}; "
                                  f"set them to the integration's client token and the hotel's access token") from None
            if e.code == 429:
                # Mews allows 200 calls per access token every 30 seconds; wait for the next pass.
                retry_after = e.headers.get("Retry-After") if e.headers else None
                wait = f" (Retry-After: {retry_after}s)" if retry_after else ""
                raise DatabaseDown(f"Mews is rate limiting the token in {self.env}{wait}") from None
            raise

    def time_zone(self):
        if self._time_zone is None:
            name = self._post("configuration/get", {})["Enterprise"]["TimeZoneIdentifier"]
            try:
                self._time_zone = ZoneInfo(name)
            except ZoneInfoNotFoundError:
                raise ConfigError(f"the hotel's time zone {name!r} isn't known to this machine (pip install tzdata)") from None
        return self._time_zone

    def reservation(self, reservation_id):
        found = self._post("reservations/getAll/2023-06-06",
                           {"ReservationIds": [reservation_id], "Limitation": {"Count": 1}})["Reservations"]
        return found[0] if found else None


class Mews(System):
    env_prefix = VERILAYS_MEWS_ENV
    check_class = MewsCheck

    def connect(self, value, env):
        """The client for the hotel whose access token is in `value`, with the integration's client token
        from VERILAYS_MEWS_CLIENT_TOKEN. Mews doesn't connect until the first call.
        """
        if CLIENT_TOKEN_ENV not in os.environ:
            raise ConfigError(f"{CLIENT_TOKEN_ENV} is not set; set it to the integration's client token")
        url = os.environ.get(URL_ENV, DEFAULT_URL)
        return MewsClient(url, os.environ[CLIENT_TOKEN_ENV], value, env)

    def check(self, client, check, params, result, row):
        check_reservation = reservation_matches(client.reservation, client.time_zone, check.lookup_field,
                                                check.fields_to_compare, check.expected_state, check.optional_fields)
        return check_reservation(params, result, row)

    def is_down(self, error):
        # Down, timed out or a 5xx. HTTPError is a URLError, so a 400 needs ruling out: it only fails its own row.
        if isinstance(error, urllib.error.HTTPError):
            return error.code >= 500
        return isinstance(error, (urllib.error.URLError, TimeoutError))
