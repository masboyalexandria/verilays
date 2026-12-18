import datetime
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from verilays.checks import CheckResult, ConfigError, DatabaseDown, by_column, lookup_value
from verilays.systems.base import System, SystemCheck

VERILAYS_CALCOM_ENV = "VERILAYS_CALCOM"
API_URL = "https://api.cal.com/v2/bookings"
API_VERSION = "2024-08-13"
CHECK_TIMEOUT_SECONDS = 5

BOOKING_FIELDS = ("start", "end", "attendee_email", "status")
BOOKING_STATUSES = ("accepted", "pending", "cancelled", "rejected")


@dataclass(kw_only=True)
class CalcomCheck(SystemCheck):
    expected_status: str = "accepted"

    def __post_init__(self):
        super().__post_init__()
        for field in self.fields_to_compare:
            if field not in BOOKING_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; a booking has {', '.join(BOOKING_FIELDS)}")
        if self.expected_status not in BOOKING_STATUSES:
            raise ValueError(f"expected_status is {self.expected_status!r}; a booking is one of {', '.join(BOOKING_STATUSES)}")


def _instant(value):
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime) or value.tzinfo is None:
        return None
    return value.astimezone(datetime.timezone.utc)


def _got(booking, field):
    if field == "attendee_email":
        return [a["email"].lower() for a in booking.get("attendees") or [] if a.get("email")]
    return booking.get(field)


def _same(field, expected, got):
    if got is None:
        return False
    if field in ("start", "end"):
        instant = _instant(expected)
        return instant is not None and instant == _instant(got)
    if field == "attendee_email":
        return str(expected).lower() in got
    return expected == got


def _shown(expected):
    if isinstance(expected, datetime.datetime):
        return expected.isoformat()
    return expected


def _compare(booking, fields_to_compare, expected_status, params):
    expected = {}
    for field, argument in fields_to_compare.items():
        if params[argument] is not None:
            expected[field] = params[argument]
    if "status" not in expected:
        expected["status"] = expected_status

    diff = {}
    for field, value in expected.items():
        got = _got(booking, field)
        if not _same(field, value, got):
            diff[field] = {"expected": _shown(value), "got": got}
    return diff


def booking_matches(fetch, lookup_field, fields_to_compare, expected_status="accepted"):
    def check(params, result, row):
        [(_, lookup_name)] = by_column(lookup_field).items()
        uid = lookup_value(params, result, lookup_name)
        key = {"booking_uid": uid}
        booking = fetch(str(uid))
        if booking is None:
            return CheckResult.not_found(key=key)
        diff = _compare(booking, fields_to_compare, expected_status, params)
        if diff:
            evidence = {"key": key, "diff": diff}
            if "status" in diff and booking.get("cancellationReason"):
                evidence["cancellation_reason"] = booking["cancellationReason"]
            return CheckResult.mismatch(**evidence)
        return CheckResult.verified(key=key)

    return check


def _error_message(error):
    try:
        return json.load(error)["error"]["message"]
    except Exception:
        return ""


class CalcomClient:
    def __init__(self, api_key, env):
        self._key = api_key
        self.env = env

    def booking(self, uid):
        request = urllib.request.Request(
            f"{API_URL}/{urllib.parse.quote(uid, safe='')}",
            headers={"Authorization": f"Bearer {self._key}", "cal-api-version": API_VERSION,
         "User-Agent": "verilays", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_SECONDS) as response:
                return json.load(response)["data"]
        except urllib.error.HTTPError as e:
            # Cal.com also answers an unknown route with 404 ("Cannot GET /v2/..."); only a missing booking is None.
            if e.code == 404 and "was not found" in _error_message(e):
                return None
            if e.code in (401, 403):
                raise ConfigError(f"Cal.com rejected the key in {self.env}; set it to a Cal.com API key that can read bookings") from None
            if e.code == 429:
                raise DatabaseDown(f"Cal.com is rate limiting the key in {self.env}") from None
            raise


class Calcom(System):
    env_prefix = VERILAYS_CALCOM_ENV
    check_class = CalcomCheck

    def connect(self, value, env):
        return CalcomClient(value, env)

    def check(self, client, check, params, result, row):
        check_booking = booking_matches(client.booking, check.lookup_field, check.fields_to_compare, check.expected_status)
        return check_booking(params, result, row)

    def is_down(self, error):
        if isinstance(error, urllib.error.HTTPError):
            return error.code >= 500
        return isinstance(error, (urllib.error.URLError, TimeoutError, DatabaseDown))
