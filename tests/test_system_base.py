from dataclasses import asdict, dataclass

import pytest

from verilays.checks import CheckResult, DatabaseDown
from verilays.systems.base import System
from verilays.systems.db import DBCheck
from verilays.systems.postgres import PostgresCheck


class Down(Exception):
    pass


@dataclass(kw_only=True)
class FakeCheck(DBCheck):
    table: str


class FakeSystem(System):
    """Counts what the base asks of it; `fail_connect` and `fail_check` make the next call raise."""
    env_prefix = "VERILAYS_FAKE"
    check_class = FakeCheck

    def __init__(self):
        self.connected, self.closed = [], []
        self.fail_connect = self.fail_check = None

    def connect(self, value, env):
        if self.fail_connect:
            raise self.fail_connect
        self.connected.append(value)
        return f"client for {value}"

    def check(self, client, check, params, result, row):
        if self.fail_check:
            raise self.fail_check
        return CheckResult("verified", {"client": client, "table": check.table})

    def is_down(self, error):
        return isinstance(error, Down)

    def close(self, client):
        self.closed.append(client)


SAVED = {"table": "bookings", "lookup_field": "id", "fields_to_compare": ["room"]}


@pytest.fixture(autouse=True)
def fake_env(monkeypatch):
    monkeypatch.setenv("VERILAYS_FAKE", "fake://main")
    monkeypatch.setenv("VERILAYS_FAKE_CRM", "fake://crm")
    monkeypatch.setenv("DATABASE_URL", "fake://app")


def test_connects_once_per_value_and_reuses_it():
    system, connections = FakeSystem(), {}
    first = system.verify_from_saved(SAVED, connections)(None, None, None)
    system.verify_from_saved(SAVED, connections)(None, None, None)
    system.verify_from_saved({**SAVED, "db": "crm"}, connections)(None, None, None)

    assert system.connected == ["fake://main", "fake://crm"]
    assert first == CheckResult("verified", {"client": "client for fake://main", "table": "bookings"})


def test_a_failed_connect_skips_the_rest_of_the_pass():
    system, connections = FakeSystem(), {}
    system.fail_connect = Down()
    with pytest.raises(Down):
        system.verify_from_saved(SAVED, connections)

    system.fail_connect = None
    with pytest.raises(DatabaseDown):
        system.verify_from_saved(SAVED, connections)
    assert system.connected == []


def test_a_connect_error_that_is_not_down_is_tried_again_on_the_next_row():
    system, connections = FakeSystem(), {}
    system.fail_connect = ValueError("bad url")
    with pytest.raises(ValueError):
        system.verify_from_saved(SAVED, connections)

    system.fail_connect = None
    system.verify_from_saved(SAVED, connections)
    assert system.connected == ["fake://main"]


def test_a_down_check_closes_the_connection_and_skips_the_rest_of_the_pass():
    system, connections = FakeSystem(), {}
    verify = system.verify_from_saved(SAVED, connections)
    system.fail_check = Down()
    with pytest.raises(Down):
        verify(None, None, None)

    assert system.closed == ["client for fake://main"]
    with pytest.raises(DatabaseDown):
        system.verify_from_saved(SAVED, connections)


def test_another_check_error_keeps_the_connection_open():
    system, connections = FakeSystem(), {}
    verify = system.verify_from_saved(SAVED, connections)
    system.fail_check = KeyError("room")  # say, a wrong table: only this row fails
    with pytest.raises(KeyError):
        verify(None, None, None)

    assert system.closed == []
    system.fail_check = None
    system.verify_from_saved(SAVED, connections)(None, None, None)
    assert system.connected == ["fake://main"]


def test_a_saved_database_check_keeps_its_keys():
    saved = asdict(PostgresCheck(table="bookings", lookup_field="id", fields_to_compare=["room"]))
    assert set(saved) == {"instance", "env_var", "db", "url_env", "lookup_field", "fields_to_compare", "duplicate_window",
                          "exists", "expected", "table", "optional_fields"}


@pytest.mark.parametrize("names, env", [
    ({"instance": "crm"}, "VERILAYS_FAKE_CRM"),
    ({"db": "crm"}, "VERILAYS_FAKE_CRM"),
    ({"env_var": "DATABASE_URL"}, "DATABASE_URL"),
    ({"url_env": "DATABASE_URL"}, "DATABASE_URL"),
    ({}, "VERILAYS_FAKE"),
])
def test_the_new_and_old_names_read_the_same_variable(names, env):
    check = FakeCheck(table="bookings", lookup_field="id", fields_to_compare=[], **names)
    assert check.read_env("VERILAYS_FAKE")[0] == env


def test_a_new_check_saves_both_names_and_reads_back_the_same():
    check = FakeCheck(table="bookings", lookup_field="id", fields_to_compare=[], instance="crm")
    saved = asdict(check)

    assert saved["instance"] == "crm" and saved["db"] == "crm"
    assert FakeCheck.from_saved(saved) == check


def test_a_row_saved_with_only_db_reads_its_instance_variable():
    system, connections = FakeSystem(), {}
    system.verify_from_saved({**SAVED, "db": "crm"}, connections)(None, None, None)
    assert system.connected == ["fake://crm"]


@pytest.mark.parametrize("names", [
    {"db": "crm", "instance": "sales"},
    {"url_env": "CRM_URL", "env_var": "DATABASE_URL"},
    {"instance": "crm", "env_var": "DATABASE_URL"},
    {"db": "crm", "env_var": "DATABASE_URL"},
    {"env_var": "postgresql://u:secret@host/shop"},
])
def test_conflicting_or_unsafe_names_are_refused(names):
    with pytest.raises(ValueError):
        FakeCheck(table="bookings", lookup_field="id", fields_to_compare=[], **names)
