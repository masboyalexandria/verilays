import os
import signal
import sys

import pytest
from click.testing import CliRunner

import verilays
from tests.conftest import DSN
from tests.test_worker import postgres_tool
from verilays import cli
from verilays.cli import load_dotenv, main

APP = f"""
import verilays
from verilays.checks import CheckResult

verilays.init({DSN!r})

@verilays.action(tool_name="ping", system="test", verify=lambda p, r, c: CheckResult.verified(seen=r))
def ping():
    return "pong"

ping()  # the tool runs and writes a pending row
"""


@pytest.fixture
def app_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", sys.path[:])  # the CLI adds cwd; undo it after the test
    return tmp_path


def worker(app, *extra):
    return CliRunner().invoke(main, ["worker", "--app", app, *extra])


def test_worker_imports_the_app_and_verifies_its_rows(db, app_dir, caplog):
    (app_dir / "cli_app_ok.py").write_text(APP)

    result = worker("cli_app_ok", "--once")

    assert result.exit_code == 0, result.output
    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    assert row["status"] == "verified"
    assert row["evidence"] == {"seen": "pong"}
    assert "→ verified" in caplog.text  # INFO is on without the test setting it


def test_worker_imports_every_app_given_and_verifies_their_rows(db, app_dir):
    (app_dir / "cli_app_first.py").write_text(APP)
    (app_dir / "cli_app_second.py").write_text(APP.replace("ping", "ping_again"))

    result = worker("cli_app_first", "--app", "cli_app_second", "--once")

    assert result.exit_code == 0, result.output
    rows = db.execute("SELECT action_type, status FROM verilays_actions ORDER BY action_type").fetchall()
    assert [(row["action_type"], row["status"]) for row in rows] == [("ping", "verified"), ("ping_again", "verified")]


def test_unknown_app_fails_with_a_clear_message(db, app_dir):
    result = worker("no_such_app", "--once")

    assert result.exit_code != 0
    assert "can't import --app no_such_app" in result.output


def test_app_that_never_calls_init_and_no_dsn_env_fails_with_a_clear_message(db, app_dir, monkeypatch):
    monkeypatch.setattr(verilays, "_dsn", None)
    monkeypatch.delenv("VERILAYS_DSN", raising=False)
    (app_dir / "cli_app_no_init.py").write_text("")

    result = worker("cli_app_no_init", "--once")

    assert result.exit_code != 0
    assert "no DSN: set VERILAYS_DSN, or have --app call verilays.init(dsn)" in result.output


def test_worker_without_app_reads_the_dsns_from_env_and_verifies(bookings, monkeypatch):
    postgres_tool()(room=4, start_time="10:00")
    monkeypatch.setattr(verilays, "_dsn", None)  # a fresh worker process: nothing called init
    monkeypatch.setenv("VERILAYS_DSN", DSN)
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)

    result = CliRunner().invoke(main, ["worker", "--once"])

    assert result.exit_code == 0, result.output
    assert bookings.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"



def test_worker_reads_the_dsns_from_a_dotenv_in_the_current_directory(bookings, app_dir, monkeypatch):
    postgres_tool()(room=4, start_time="10:00")
    monkeypatch.setattr(verilays, "_dsn", None)
    monkeypatch.delenv("VERILAYS_DSN", raising=False)
    monkeypatch.delenv("VERILAYS_POSTGRES_BOOKINGS", raising=False)
    (app_dir / ".env").write_text(f"# the action store\nVERILAYS_DSN={DSN}\n\nexport VERILAYS_POSTGRES_BOOKINGS='{DSN}'\n")

    result = CliRunner().invoke(main, ["worker", "--once"])

    assert result.exit_code == 0, result.output
    assert bookings.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"



def test_env_file_reads_the_settings_from_another_path(app_dir, monkeypatch):
    monkeypatch.delenv("VERILAYS_DSN", raising=False)
    (app_dir / "deploy").mkdir()
    (app_dir / "deploy" / "worker.env").write_text("VERILAYS_DSN=postgresql://nowhere:1/x\n")

    result = CliRunner().invoke(main, ["report", "--env-file", "deploy/worker.env"])

    assert os.environ["VERILAYS_DSN"] == "postgresql://nowhere:1/x"
    assert "no DSN" not in result.output


def test_env_file_that_does_not_exist_fails_with_a_clear_message(app_dir):
    result = CliRunner().invoke(main, ["worker", "--once", "--env-file", "missing.env"])

    assert result.exit_code != 0
    assert "missing.env not found" in result.output

def test_a_variable_already_set_wins_over_the_dotenv(app_dir, monkeypatch):
    monkeypatch.setenv("VERILAYS_DSN", "from-the-shell")
    (app_dir / ".env").write_text("VERILAYS_DSN=from-the-file\n")

    load_dotenv(app_dir / ".env")

    assert os.environ["VERILAYS_DSN"] == "from-the-shell"

def test_without_once_fails_and_checks_nothing(db, app_dir):
    (app_dir / "cli_app_no_once.py").write_text(APP)

    result = worker("cli_app_no_once")

    assert result.exit_code != 0
    assert "pass --once" in result.output
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def test_once_and_every_together_fail(db):
    result = CliRunner().invoke(main, ["worker", "--once", "--every", "1"])

    assert result.exit_code != 0
    assert "not both" in result.output



def test_every_runs_the_loop_and_sigterm_stops_it(db, monkeypatch):
    calls = []

    def fake_run_every(seconds, stop):
        calls.append(seconds)
        signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)  # what docker stop triggers
        assert stop.is_set()

    monkeypatch.setattr(cli, "run_every", fake_run_every)
    default_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        result = CliRunner().invoke(main, ["worker", "--every", "5"])
    finally:
        signal.signal(signal.SIGTERM, default_sigterm)

    assert result.exit_code == 0, result.output
    assert calls == [5.0]


def test_worker_start_retries_check_errors_after_the_config_is_fixed(bookings, monkeypatch):
    monkeypatch.delenv("VERILAYS_POSTGRES_BOOKINGS", raising=False)
    postgres_tool()(room=4, start_time="10:00")
    CliRunner().invoke(main, ["worker", "--once"])
    assert bookings.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "check_error"

    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)  # the fix, then a restart
    result = CliRunner().invoke(main, ["worker", "--once"])

    assert result.exit_code == 0, result.output
    row = bookings.execute("SELECT status, error FROM verilays_actions").fetchone()
    assert row == {"status": "verified", "error": None}


@pytest.mark.parametrize("flags, folder", [([], ".agents/skills"), (["--claude"], ".claude/skills")])
def test_skill_copies_the_skill_into_the_skills_folder(app_dir, flags, folder):
    result = CliRunner().invoke(main, ["skill", *flags])

    assert result.exit_code == 0, result.output
    assert (app_dir / folder / "verilays" / "SKILL.md").exists()
    assert (app_dir / folder / "verilays" / "references" / "postgres.md").exists()
    assert (app_dir / folder / "verilays" / "references" / "lookback.md").exists()
