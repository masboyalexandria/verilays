import logging
import threading
import time

import pytest

import verilays
from tests.conftest import DSN
from tests.test_cli import app_dir, worker  # noqa: F401  (app_dir is a fixture)
from verilays.checks import CheckResult


def worker_threads():
    return [t for t in threading.enumerate() if t.name == "verilays-worker"]


@pytest.fixture
def no_worker(monkeypatch):
    """No worker started yet in this process; stops the one the test starts."""
    stop = threading.Event()
    monkeypatch.setattr(verilays, "_worker_running", False)
    monkeypatch.setattr(verilays, "_worker_stop", stop)
    verilays_log = logging.getLogger("verilays")
    monkeypatch.setattr(verilays_log, "handlers", [])
    monkeypatch.setattr(verilays_log, "level", logging.NOTSET)
    yield verilays_log
    stop.set()
    for thread in worker_threads():
        thread.join(5)


def ping_tool():
    @verilays.action(tool_name="ping", system="test", verify=lambda p, r, c: CheckResult.verified(seen=r))
    def ping():
        return "pong"

    return ping


def test_without_worker_every_no_worker_starts(db, no_worker):
    verilays.init(DSN)

    assert worker_threads() == []


def test_worker_every_checks_pending_actions_in_this_process(db, no_worker):
    verilays.init(DSN, worker_every=0.1)
    ping_tool()()

    for _ in range(50):
        row = db.execute("SELECT * FROM verilays_actions").fetchone()
        if row["status"] != "pending":
            break
        time.sleep(0.1)
    assert row["status"] == "verified"


def test_with_no_app_logging_the_verdicts_are_shown(db, no_worker, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "handlers", [])  # an app that set up no logging

    verilays.init(DSN, worker_every=60)

    assert no_worker.level == logging.INFO
    assert len(no_worker.handlers) == 1


def test_app_logging_is_left_alone(db, no_worker, monkeypatch):
    monkeypatch.setattr(logging.getLogger(), "handlers", [logging.StreamHandler()])  # the app's own setup
    no_worker.setLevel(logging.WARNING)

    verilays.init(DSN, worker_every=60)

    assert no_worker.handlers == []  # lines go to the app's handler once, not twice
    assert no_worker.level == logging.WARNING


def test_init_twice_starts_one_worker(db, no_worker):
    verilays.init(DSN, worker_every=60)
    verilays.init(DSN, worker_every=60)

    assert len(worker_threads()) == 1


@pytest.mark.parametrize("bad", ["10", 0, -1])
def test_worker_every_must_be_a_positive_number(db, no_worker, bad):
    with pytest.raises(ValueError):
        verilays.init(DSN, worker_every=bad)
    assert worker_threads() == []


def test_cli_worker_starts_no_second_worker_from_the_apps_init(db, no_worker, app_dir):  # noqa: F811
    app = f"import verilays\nverilays.init({DSN!r}, worker_every=60)\n"
    (app_dir / "cli_app_worker_every.py").write_text(app)

    result = worker("cli_app_worker_every", "--once")

    assert result.exit_code == 0, result.output
    assert worker_threads() == []
