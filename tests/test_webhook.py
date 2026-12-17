import datetime
import http.server
import json
import threading

import pytest

import verilays
from verilays.checks import CheckResult
from verilays.worker import retry_check_errors, run_once
from tests.conftest import DSN
from tests.test_worker import SECOND, book_tool, in_trace, late_deadline, only_row, postgres_tool


class WebhookServer(http.server.ThreadingHTTPServer):
    """A local webhook that records each JSON body it gets, and answers with `answer`."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), WebhookHandler)
        self.received = []
        self.answer = 200

    def statuses(self):
        return [body["status"] for body in self.received]


class WebhookHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        body = json.loads(self.rfile.read(length))
        self.server.received.append(body)
        self.send_response(self.server.answer)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def webhook(monkeypatch):
    server = WebhookServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setenv("VERILAYS_WEBHOOK_URL", f"http://{host}:{port}/hook")
    yield server
    server.shutdown()
    server.server_close()


def test_missing_is_sent_once_when_the_late_window_ends_with_null_trace_ids(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")  # says {"id": 999}, wrote nothing
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline - SECOND)
    assert webhook.received == []

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "missing"
    assert webhook.received == []  # not final yet: the late window could still find the write

    run_once(now=late)
    run_once(now=late + SECOND)

    [body] = webhook.received
    assert body["status"] == "missing"
    assert body["tool_name"] == "create_booking"
    assert body["action_id"] == str(only_row(bookings)["action_id"])
    assert body["params"] == {"room": 4, "start_time": "10:00"}
    assert body["evidence"] == {"key": {"id": 999}}
    assert body["run_id"] is None
    assert body["span_id"] is None
    assert only_row(bookings)["notified"]


def test_action_in_a_trace_sends_its_trace_and_span(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)

    run_once(now=late_deadline(only_row(bookings)))

    [body] = webhook.received
    assert body["run_id"] == "a" * 32
    assert body["span_id"] == "b" * 16


def test_mismatch_is_sent_only_once_its_late_window_passes(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "mismatch"
    assert webhook.received == []

    run_once(now=deadline)
    assert webhook.received == []  # the late window could still see the write corrected

    run_once(now=late)
    run_once(now=late + SECOND)

    assert webhook.statuses() == ["mismatch"]
    assert webhook.received[0]["evidence"]["diff"] == {"room": {"expected": 4, "got": "9"}}


def test_a_write_found_in_the_late_window_is_never_sent(bookings, webhook):
    book_tool(writes=False)(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]
    late = late_deadline(only_row(bookings))

    run_once(now=deadline)
    assert only_row(bookings)["status"] == "missing"

    bookings.execute("INSERT INTO bookings (id, room, start_time) VALUES (999, 4, '10:00')")
    run_once(now=deadline + 30 * SECOND)
    run_once(now=late + SECOND)

    assert only_row(bookings)["status"] == "verified_late"
    assert webhook.received == []


def test_mismatch_fixed_before_the_deadline_is_never_sent(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET room = 9")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    bookings.execute("UPDATE bookings SET room = 4")
    run_once(now=deadline - 20 * SECOND)
    run_once(now=deadline)

    assert only_row(bookings)["status"] == "verified"
    assert webhook.received == []


def test_ambiguous_is_sent_right_away_before_the_deadline(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    bookings.execute("UPDATE bookings SET room = 9")
    run_once(now=deadline - 20 * SECOND)

    assert webhook.statuses() == ["ambiguous"]


def test_expired_is_sent(db, webhook):
    @verilays.action(tool_name="notify", system="crm", verify=lambda p, r, c: 1 / 0)
    def notify():
        return None

    notify()

    run_once(now=late_deadline(only_row(db)))

    [body] = webhook.received
    assert body["status"] == "expired"
    assert body["error"]


def test_verified_is_never_sent(bookings, webhook):
    book_tool()(room=4, start_time="10:00")
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - SECOND)
    run_once(now=late_deadline(only_row(bookings)) + SECOND)

    assert only_row(bookings)["status"] == "verified"
    assert webhook.received == []


def test_down_webhook_is_tried_once_per_pass_and_sent_when_it_is_back(bookings, webhook):
    book_tool(writes=False)(room=1, start_time="10:00")
    book_tool(writes=False)(room=2, start_time="10:00")
    late = max(late_deadline(r) for r in bookings.execute("SELECT * FROM verilays_actions"))
    webhook.answer = 500

    run_once(now=late)

    # The checks still ran; only the first send was tried.
    statuses = [r["status"] for r in bookings.execute("SELECT status FROM verilays_actions")]
    assert statuses == ["missing", "missing"]
    assert len(webhook.received) == 1

    webhook.answer = 200
    webhook.received.clear()
    run_once(now=late + SECOND)

    assert webhook.statuses() == ["missing", "missing"]
    notified = [r["notified"] for r in bookings.execute("SELECT notified FROM verilays_actions")]
    assert notified == [True, True]


def test_without_a_webhook_url_nothing_is_marked_notified(bookings, monkeypatch):
    monkeypatch.delenv("VERILAYS_WEBHOOK_URL", raising=False)
    book_tool(writes=False)(room=4, start_time="10:00")

    run_once(now=only_row(bookings)["deadline_at"])

    row = only_row(bookings)
    assert row["status"] == "missing"
    assert not row["notified"]


def test_every_failure_status_is_sent(bookings, webhook):
    for status in ("missing", "mismatch", "ambiguous", "expired"):
        book_tool(writes=False)(room=4, start_time="10:00")
        bookings.execute("UPDATE verilays_actions SET status = %s, deadline_at = now() WHERE status = 'pending'",
                         (status,))

    run_once(now=datetime.datetime.now(datetime.timezone.utc) + SECOND)

    assert sorted(webhook.statuses()) == ["ambiguous", "expired", "mismatch", "missing"]


def test_config_error_is_sent_right_away_naming_the_setting(bookings, webhook, monkeypatch):
    monkeypatch.delenv("VERILAYS_POSTGRES_BOOKINGS", raising=False)
    postgres_tool()(room=4, start_time="10:00")

    run_once()

    [body] = webhook.received
    assert body["status"] == "check_error"
    assert "VERILAYS_POSTGRES_BOOKINGS" in body["text"]


def test_missing_that_hits_a_config_error_is_sent_again_after_the_restart(bookings, webhook, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)
    postgres_tool()(room=4, start_time="10:00")
    bookings.execute("DELETE FROM bookings")
    run_once(now=only_row(bookings)["deadline_at"])
    monkeypatch.delenv("VERILAYS_POSTGRES_BOOKINGS")
    run_once(now=only_row(bookings)["deadline_at"] + SECOND)
    assert webhook.statuses() == ["check_error"]

    monkeypatch.setenv("VERILAYS_POSTGRES_BOOKINGS", DSN)  # config fixed, worker restarted
    retry_check_errors()
    run_once(now=late_deadline(only_row(bookings)))

    assert webhook.statuses() == ["check_error", "missing"]
