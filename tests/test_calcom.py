import datetime
import io
import json
import urllib.error

import pytest

import verilays
from verilays.checks import ConfigError, DatabaseDown
from verilays.systems import calcom
from verilays.systems.calcom import Calcom, CalcomCheck, CalcomClient, booking_matches
from verilays.worker import run_once

BOOKING = {
    "uid": "u1",
    "start": "2027-01-06T06:30:00.000Z",
    "end": "2027-01-06T07:00:00.000Z",
    "status": "accepted",
    "attendees": [{"email": "Pp@Example.com"}],
}
FIELDS = {"start": "start", "attendee_email": "email"}
PARAMS = {"start": "2027-01-06T12:00:00+05:30", "email": "pp@example.com"}
RESULT = {"uid": "u1"}


def run(booking, params=PARAMS, fields=FIELDS, status="accepted", result=RESULT):
    check = booking_matches(lambda uid: booking, "uid", fields, status)
    return check(params, result, None)


# --- happy path ---

def test_verified():
    assert run(BOOKING).status == "verified"


def test_same_instant_in_different_offset_verifies():
    assert run(BOOKING, {**PARAMS, "start": "2027-01-06T06:30:00Z"}).status == "verified"


def test_email_is_case_insensitive():
    assert run(BOOKING, {**PARAMS, "email": "PP@EXAMPLE.COM"}).status == "verified"


def test_uid_falls_back_to_params():
    check = booking_matches(lambda uid: BOOKING, "uid", FIELDS)
    assert check({**PARAMS, "uid": "u1"}, "not a dict", None).status == "verified"


# --- not found / mismatch ---

def test_not_found():
    r = booking_matches(lambda uid: None, "uid", FIELDS)(PARAMS, RESULT, None)
    assert r.status == "not_found"
    assert r.evidence["key"] == {"booking_uid": "u1"}


def test_wrong_time_is_mismatch_with_diff():
    r = run(BOOKING, {**PARAMS, "start": "2027-01-06T13:00:00+05:30"})
    assert r.status == "mismatch"
    assert "start" in r.evidence["diff"]


def test_timezone_less_time_is_mismatch_not_local_time():
    assert run(BOOKING, {**PARAMS, "start": "2027-01-06T12:00:00"}).status == "mismatch"


def test_unparseable_time_is_mismatch():
    assert run(BOOKING, {**PARAMS, "start": "next tuesday"}).status == "mismatch"


def test_datetime_object_expected_value_is_json_safe():
    tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    r = run(BOOKING, {**PARAMS, "start": datetime.datetime(2027, 1, 6, 13, 0, tzinfo=tz)})
    assert r.status == "mismatch"
    assert isinstance(r.evidence["diff"]["start"]["expected"], str)


def test_wrong_email_is_mismatch():
    assert run(BOOKING, {**PARAMS, "email": "other@example.com"}).status == "mismatch"


@pytest.mark.parametrize("attendees", [None, [], [{}]])
def test_missing_or_empty_attendees_is_mismatch_not_crash(attendees):
    assert run({**BOOKING, "attendees": attendees}).status == "mismatch"


def test_missing_attendees_key_is_mismatch():
    booking = {k: v for k, v in BOOKING.items() if k != "attendees"}
    assert run(booking).status == "mismatch"


# --- status ---

def test_cancelled_booking_is_mismatch_with_reason():
    r = run({**BOOKING, "status": "cancelled", "cancellationReason": "client asked"})
    assert r.status == "mismatch"
    assert r.evidence["diff"]["status"]["got"] == "cancelled"
    assert r.evidence["cancellation_reason"] == "client asked"


def test_pending_verifies_only_when_expected():
    pending = {**BOOKING, "status": "pending"}
    assert run(pending).status == "mismatch"
    assert run(pending, status="pending").status == "verified"


def test_status_argument_overrides_expected_status():
    fields = {**FIELDS, "status": "status"}
    pending = {**BOOKING, "status": "pending"}
    assert run(pending, {**PARAMS, "status": "pending"}, fields).status == "verified"


def test_none_argument_is_skipped():
    assert run(BOOKING, {**PARAMS, "email": None}).status == "verified"


# --- CalcomCheck validation ---

def test_list_shorthand_becomes_mapping():
    c = CalcomCheck(lookup_field="booking_uid", fields_to_compare=["start", "end"])
    assert c.fields_to_compare == {"start": "start", "end": "end"}


def test_unknown_field_rejected():
    with pytest.raises(ValueError):
        CalcomCheck(lookup_field="booking_uid", fields_to_compare=["location"])


def test_unknown_status_rejected():
    with pytest.raises(ValueError):
        CalcomCheck(lookup_field="booking_uid", fields_to_compare=["start"], expected_status="done")


def test_wrong_type_rejected():
    with pytest.raises(TypeError):
        CalcomCheck(lookup_field=5, fields_to_compare=["start"])


def test_from_saved_ignores_unknown_keys():
    saved = {"lookup_field": "booking_uid", "fields_to_compare": {"start": "start"}, "future_key": 1}
    assert CalcomCheck.from_saved(saved).lookup_field == {"booking_uid": "booking_uid"}


# --- CalcomClient HTTP mapping ---

# The 404 bodies Cal.com sends for a missing booking and for an unknown route.
BOOKING_NOT_FOUND = "Booking with uid=u1 was not found in the database"
UNKNOWN_ROUTE = "Cannot GET /v2/bookingz/u1"


def http_error(code, message=None):
    body = json.dumps({"status": "error", "error": {"code": "NotFoundException", "message": message}}).encode()
    return urllib.error.HTTPError("https://api.cal.com", code, "x", {}, io.BytesIO(body) if message else None)


@pytest.mark.parametrize("code, message, expected", [
    (404, BOOKING_NOT_FOUND, None),
    (404, UNKNOWN_ROUTE, urllib.error.HTTPError),
    (404, None, urllib.error.HTTPError),
    (401, None, ConfigError), (403, None, ConfigError),
    (429, None, DatabaseDown), (500, None, urllib.error.HTTPError)])
def test_http_errors(monkeypatch, code, message, expected):
    def boom(*a, **k):
        raise http_error(code, message)
    monkeypatch.setattr(calcom.urllib.request, "urlopen", boom)
    client = CalcomClient("secret-key", "VERILAYS_CALCOM")
    if expected is None:
        assert client.booking("u1") is None
    else:
        with pytest.raises(expected) as e:
            client.booking("u1")
        assert "secret-key" not in str(e.value)


def test_uid_is_url_quoted(monkeypatch):
    seen = {}

    def fake(request, timeout):
        seen["url"] = request.full_url
        raise http_error(404, BOOKING_NOT_FOUND)
    monkeypatch.setattr(calcom.urllib.request, "urlopen", fake)
    CalcomClient("k", "E").booking("../x?y=1")
    assert seen["url"].endswith("/bookings/..%2Fx%3Fy%3D1")


# --- verify_from_saved ---

verify_from_saved = Calcom().verify_from_saved

SAVED = {"lookup_field": "uid", "fields_to_compare": {"start": "start"}}


def test_missing_env_var_is_config_error(monkeypatch):
    monkeypatch.delenv("VERILAYS_CALCOM", raising=False)
    with pytest.raises(ConfigError):
        verify_from_saved(SAVED, {})


def test_instance_reads_suffixed_env_var(monkeypatch):
    monkeypatch.delenv("VERILAYS_CALCOM", raising=False)
    monkeypatch.setenv("VERILAYS_CALCOM_EU", "k")
    connections = {}
    verify_from_saved({**SAVED, "instance": "eu"}, connections)
    assert "k" in connections


def test_connection_is_reused_within_a_pass(monkeypatch):
    monkeypatch.setenv("VERILAYS_CALCOM", "k")
    connections = {}
    verify_from_saved(SAVED, connections)
    first = connections["k"]
    verify_from_saved(SAVED, connections)
    assert connections["k"] is first


def test_network_failure_marks_client_down_for_the_pass(monkeypatch):
    monkeypatch.setenv("VERILAYS_CALCOM", "k")

    def down(*a, **k):
        raise urllib.error.URLError("no route")
    monkeypatch.setattr(calcom.urllib.request, "urlopen", down)
    connections = {}
    verify = verify_from_saved(SAVED, connections)
    with pytest.raises(urllib.error.URLError):
        verify({"start": "2027-01-06T12:00:00+05:30"}, {"uid": "u1"}, None)
    assert connections["k"] is None
    with pytest.raises(DatabaseDown):
        verify_from_saved(SAVED, connections)


# --- duplicates, through the worker ---

def test_the_same_booking_twice_is_listed_as_a_duplicate(db, monkeypatch):
    # The tool timed out, the agent retried, and Cal.com now holds two bookings for the same slot.
    monkeypatch.setenv("VERILAYS_CALCOM", "k")
    monkeypatch.setattr(CalcomClient, "booking", lambda self, uid: {**BOOKING, "uid": uid})

    @verilays.action.calcom(lookup_field="uid", fields_to_compare=FIELDS)
    def book(start, email, uid):
        return {"uid": uid}

    book(**PARAMS, uid="u1")
    book(**PARAMS, uid="u2")
    run_once()

    first, again = db.execute("SELECT action_id, status, duplicate_of FROM verilays_actions ORDER BY created_at").fetchall()
    assert (first["status"], again["status"]) == ("verified", "verified")
    assert first["duplicate_of"] is None
    assert again["duplicate_of"] == first["action_id"]
