"""The tester's parts that need no telephony packages: settings, the command, the test slot, the run's verdicts."""
import builtins
import datetime
from zoneinfo import ZoneInfo

import pytest
from click.testing import CliRunner

import verilays
from verilays.cli import main
from verilays.systems import google_calendar
from verilays.tester.settings import REQUIRED, MissingSettings, SettingsError, load
from verilays.tester.notes import Notes
from verilays.tester.run import CalendarDown, StoreDown, booked_times, check_store, summary
from verilays.tester.slot import test_slot
from tests.conftest import DSN
from tests.test_google_calendar import FakeCalendar
from verilays.worker import run_once

ENV = {name: f"value-of-{name}" for name in REQUIRED}


def test_all_settings_present():
    settings = load(ENV)
    assert settings.sip_trunk == "value-of-VERILAYS_TESTER_SIP_TRUNK"
    assert settings.caller_id is None


def test_every_missing_setting_is_named():
    env = {**ENV, "LIVEKIT_URL": "", "VERILAYS_TESTER_EMAIL": ""}
    with pytest.raises(MissingSettings, match="LIVEKIT_URL, VERILAYS_TESTER_EMAIL"):
        load(env)


def test_the_slot_is_a_working_day_a_few_days_ahead_at_ten():
    tuesday = datetime.date(2026, 12, 1)
    assert test_slot(tuesday) == datetime.datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Asia/Jerusalem"))  # Fri, Sat skipped
    assert test_slot(datetime.date(2026, 12, 6)).date() == datetime.date(2026, 12, 9)


def test_a_plus_address_is_refused_because_google_calendar_never_adds_its_invites():
    with pytest.raises(SettingsError, match=r"VERILAYS_TESTER_EMAIL.*without a \+"):
        load({**ENV, "VERILAYS_TESTER_EMAIL": "tests+calls@gmail.com"})


def test_a_day_that_already_has_an_invite_is_skipped():
    today = datetime.date(2026, 12, 1)
    assert test_slot(today, taken={test_slot(today)}).date() == datetime.date(2026, 12, 7)


def invite(event_id, start, email, status="confirmed"):
    return {"id": event_id, "status": status, "start": {"dateTime": start}, "attendees": [{"email": email}]}


def test_the_times_already_taken_include_cancelled_invites_to_the_test_address_only(monkeypatch):
    events = [invite("a", "2026-12-06T08:00:00Z", "Tests@example.com"),
              invite("b", "2026-12-07T10:00:00+02:00", "tests@example.com", status="cancelled"),
              invite("c", "2026-12-08T10:00:00+02:00", "someone@else.com"),
              {"id": "d", "status": "cancelled"}]  # a deleted event Google kept only the id of
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar(events))

    taken = booked_times("calendar-id", "tests@example.com", since=datetime.datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC")))

    assert taken == {SLOT, SLOT + datetime.timedelta(days=1)}


def test_an_unreadable_calendar_is_reported_by_name(monkeypatch):
    def refused():
        raise RuntimeError("404 Not Found")

    monkeypatch.setattr(google_calendar, "_service", refused)
    with pytest.raises(CalendarDown, match="VERILAYS_GOOGLE_CALENDAR.*404"):
        booked_times("calendar-id", "tests@example.com", since=datetime.datetime(2026, 12, 1, tzinfo=ZoneInfo("UTC")))


def test_a_line_that_could_not_book_is_reported_as_such(db):
    text = summary(DSN, "no-such-run", "completed", Notes(ended=True, refused=True), "t@example.com", sleep=None)
    assert "couldn't book on the call" in text


def test_a_time_that_already_had_an_invite_gets_no_verdict(db):
    notes = Notes(booked=SLOT, cancelled=True, ended=True, already_there=True)
    text = summary(DSN, "no-such-run", "completed", notes, "t@example.com", sleep=None)
    assert "already had an invite" in text and "can't be checked" in text


def run_command(monkeypatch, env, *args):
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return CliRunner().invoke(main, ["tester", "run", *args])


def test_a_missing_setting_stops_before_any_call(monkeypatch):
    result = run_command(monkeypatch, {}, "--number", "+97230000000", "--language", "he")
    assert result.exit_code == 1
    assert "VERILAYS_TESTER_SIP_TRUNK" in result.output


@pytest.mark.parametrize("number", ["03-000-0000", "0521234567", "+972 3 000 0000", "4444"])
def test_a_number_not_in_international_form_is_refused(monkeypatch, number):
    result = run_command(monkeypatch, ENV, "--number", number, "--language", "he")
    assert result.exit_code == 2 and "international" in result.output


def test_without_the_extra_it_says_to_install_it(monkeypatch):
    real_import = builtins.__import__

    def no_livekit(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "verilays.tester.run_command":
            raise ModuleNotFoundError("No module named 'livekit'", name="livekit")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", no_livekit)
    result = run_command(monkeypatch, ENV, "--number", "+97230000000", "--language", "he")
    assert result.exit_code == 1 and "verilays[tester]" in result.output


def test_one_pass_can_check_a_single_run(db):
    @verilays.action(system="custom", verify=lambda p, r, row: verilays.checks.CheckResult.verified())
    def book(n):
        return {}

    book(1)
    book(2)
    db.execute("UPDATE verilays_actions SET run_id = 'mine' WHERE params @> '{\"n\": 1}'")
    run_once(run_id="mine")

    rows = db.execute("SELECT status FROM verilays_actions ORDER BY created_at").fetchall()
    assert [row["status"] for row in rows] == ["verified", "pending"]


SLOT = datetime.datetime(2026, 12, 6, 10, 0, tzinfo=ZoneInfo("Asia/Jerusalem"))


def test_a_booking_the_caller_never_cancelled_is_warned_about(db):
    text = summary(DSN, "no-such-run", "completed", Notes(booked=SLOT, ended=True), "tests+v1@example.com", sleep=None)
    assert "may still be on their calendar" in text and "tests+v1@example.com" in text


def test_a_booking_that_could_not_be_recorded_says_so_instead_of_printing_nothing(db):
    text = summary(DSN, "no-such-run", "completed", Notes(booked=SLOT, cancelled=True), "t@example.com", sleep=None)
    assert "nothing was recorded" in text


def test_no_confirmed_booking_says_there_is_nothing_to_check(db):
    assert "nothing to check" in summary(DSN, "x", "completed", Notes(ended=True), "t@example.com", sleep=None)


def test_an_unreachable_store_stops_before_any_call():
    with pytest.raises(StoreDown):
        check_store("postgresql://nobody:nothing@localhost:1/none")
