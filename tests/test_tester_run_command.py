"""What `verilays tester run` does before it dials: no phone, no speech, no real calendar."""
import datetime

import pytest
from click.testing import CliRunner

pytest.importorskip("livekit.agents", reason="needs the tester extra: uv sync --extra tester")

from tests.conftest import DSN  # noqa: E402
from verilays.cli import main  # noqa: E402
from verilays.tester import run_command  # noqa: E402
from verilays.tester.run import CalendarDown  # noqa: E402
from verilays.tester.settings import REQUIRED, load  # noqa: E402
from verilays.tester.slot import TIMEZONE, test_slot  # noqa: E402

SETTINGS = load({**{name: f"value-of-{name}" for name in REQUIRED},
                 "VERILAYS_DSN": DSN, "VERILAYS_TESTER_EMAIL": "tests@example.com"})


def dialled(monkeypatch):
    """Stands in for the call: the callers that would have been dialled with."""
    callers = []

    async def no_phone(settings, number, language, caller):
        callers.append(caller)
        return "no answer"

    monkeypatch.setattr(run_command, "_call", no_phone)
    return callers


def test_the_caller_gives_the_plain_test_address_and_avoids_taken_times(db, monkeypatch):
    first = test_slot(datetime.datetime.now(TIMEZONE).date())
    monkeypatch.setattr(run_command, "booked_times", lambda calendar, email, since: {first})
    callers = dialled(monkeypatch)

    run_command.run_tester(SETTINGS, "+97230000000", "en")

    [caller] = callers
    assert caller.email == "tests@example.com"
    assert caller.slot != first and caller.taken == {first}


def test_an_unreadable_calendar_stops_before_any_call(db, monkeypatch):
    def refused(calendar, email, since):
        raise CalendarDown("can't read the calendar")

    monkeypatch.setattr(run_command, "booked_times", refused)
    callers = dialled(monkeypatch)

    with pytest.raises(CalendarDown):
        run_command.run_tester(SETTINGS, "+97230000000", "en")
    assert callers == []


def test_the_command_says_why_it_did_not_call(db, monkeypatch):
    def refused(calendar, email, since):
        raise CalendarDown("can't read the calendar in VERILAYS_GOOGLE_CALENDAR: 404")

    monkeypatch.setattr(run_command, "booked_times", refused)
    for name in REQUIRED:
        monkeypatch.setenv(name, "value")
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.setenv("VERILAYS_TESTER_EMAIL", "tests@example.com")

    result = CliRunner().invoke(main, ["tester", "run", "--number", "+97230000000"])

    assert result.exit_code == 1 and "can't read the calendar" in result.output
