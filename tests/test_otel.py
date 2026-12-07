"""Each final verdict in a trace is exported once as a verilays.check span under the tool call (#125)."""

import base64
import http.server
import threading

import pytest
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.semconv._incubating.attributes import gen_ai_attributes

from tests.test_worker import SECOND, book_tool, in_trace, late_deadline, only_row
from verilays import otel, worker
from verilays.worker import run_once


class KeptExporter(InMemorySpanExporter):
    """An in-memory exporter that survives the worker's shutdown at the end of each pass,
    so one instance collects the spans of every pass."""

    def shutdown(self):
        pass


class FailingExporter(KeptExporter):
    """Answers FAILURE, like an OTLP backend that is down, until `up` is set."""

    def __init__(self):
        super().__init__()
        self.up = False

    def export(self, spans):
        if not self.up:
            return SpanExportResult.FAILURE
        return super().export(spans)


@pytest.fixture
def exporter(monkeypatch):
    """One in-memory exporter that every pass gets from open_exporter."""
    exporter = KeptExporter()
    monkeypatch.setattr(otel, "open_exporter", lambda: exporter)
    return exporter


def labels(exporter):
    return [span.attributes[otel.EVALUATION_SCORE_LABEL] for span in exporter.get_finished_spans()]


def test_final_verdict_is_exported_once(bookings, exporter):
    book_tool(writes=False)(room=4, start_time="10:00")  # says {"id": 999}, wrote nothing
    in_trace(bookings)
    late = late_deadline(only_row(bookings))

    run_once(now=late)
    run_once(now=late + SECOND)

    assert labels(exporter) == ["missing"]
    assert only_row(bookings)["otel_exported"]


def test_pending_is_never_exported(bookings, exporter):
    book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)

    run_once(now=only_row(bookings)["deadline_at"] - SECOND)

    assert only_row(bookings)["status"] == "pending"
    assert labels(exporter) == []


def test_action_outside_a_trace_is_not_exported(bookings, exporter):
    book_tool(writes=False)(room=4, start_time="10:00")

    run_once(now=late_deadline(only_row(bookings)))

    assert only_row(bookings)["status"] == "missing"
    assert labels(exporter) == []


def test_mismatch_waits_out_the_late_window_then_exports_verified_late_once(bookings, exporter):
    book_tool()(room=4, start_time="10:00")
    bookings.execute("UPDATE bookings SET start_time = '11:00'")
    in_trace(bookings)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    run_once(now=deadline + 10 * SECOND)
    assert only_row(bookings)["status"] == "mismatch"
    assert labels(exporter) == []  # a later check can still make it verified_late

    bookings.execute("UPDATE bookings SET start_time = '10:00'")
    run_once(now=deadline + 20 * SECOND)
    run_once(now=deadline + 30 * SECOND)

    assert labels(exporter) == ["verified_late"]


def test_verified_is_exported_only_after_its_deadline(bookings, exporter):
    book_tool()(room=4, start_time="10:00")
    in_trace(bookings)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    assert only_row(bookings)["status"] == "verified"
    assert labels(exporter) == []  # a recheck before the deadline can still make it ambiguous

    run_once(now=deadline)

    assert labels(exporter) == ["verified"]


def test_span_is_a_child_of_the_tool_call_with_the_semconv_verdict(bookings, exporter):
    book_tool()(room=4, start_time="10:00")
    in_trace(bookings, run_id="a" * 32, span_id="b" * 16)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    run_once(now=deadline)

    [span] = exporter.get_finished_spans()
    assert span.name == "verilays.check"
    assert span.context.trace_id == int("a" * 32, 16)
    assert span.parent.span_id == int("b" * 16, 16)
    assert span.attributes[gen_ai_attributes.GEN_AI_EVALUATION_NAME] == "verilays"
    assert span.attributes[gen_ai_attributes.GEN_AI_EVALUATION_SCORE_LABEL] == "verified"
    assert span.attributes[gen_ai_attributes.GEN_AI_EVALUATION_SCORE_VALUE] == 1
    assert gen_ai_attributes.GEN_AI_EVALUATION_EXPLANATION in span.attributes
    [event] = span.events
    assert event.name == "gen_ai.evaluation.result"
    assert event.attributes == span.attributes


def test_failing_verdict_scores_zero(bookings, exporter):
    book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)

    run_once(now=late_deadline(only_row(bookings)))

    [span] = exporter.get_finished_spans()
    assert span.attributes[otel.EVALUATION_SCORE_VALUE] == 0


def test_failed_export_leaves_the_row_unmarked_and_the_next_pass_resends_it(bookings, monkeypatch):
    exporter = FailingExporter()
    monkeypatch.setattr(otel, "open_exporter", lambda: exporter)
    book_tool()(room=4, start_time="10:00")
    in_trace(bookings)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    run_once(now=deadline)
    assert only_row(bookings)["status"] == "verified"
    assert not only_row(bookings)["otel_exported"]

    exporter.up = True
    run_once(now=deadline + SECOND)

    assert labels(exporter) == ["verified"]
    assert only_row(bookings)["otel_exported"]


def test_no_env_vars_means_no_exporter_and_the_check_still_runs(bookings, monkeypatch):
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "BRAINTRUST_API_KEY",
                 "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    book_tool()(room=4, start_time="10:00")
    in_trace(bookings)

    assert otel.open_exporter() is None
    run_once(now=only_row(bookings)["deadline_at"] - 30 * SECOND)

    assert only_row(bookings)["status"] == "verified"
    assert not only_row(bookings)["otel_exported"]


class OtlpServer(http.server.ThreadingHTTPServer):
    """A local OTLP endpoint that records the path and Authorization header of each request."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), OtlpHandler)
        self.received = []


class OtlpHandler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers["Content-Length"])
        self.rfile.read(length)
        self.server.received.append((self.path, self.headers["Authorization"]))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


def test_langfuse_keys_alone_send_the_span_to_langfuses_otlp_endpoint(bookings, monkeypatch):
    server = OtlpServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    monkeypatch.setattr(worker, "PLATFORMS", [])  # only the span, not the Langfuse score
    monkeypatch.setenv("LANGFUSE_BASE_URL", f"http://{host}:{port}")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-1")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-2")
    book_tool()(room=4, start_time="10:00")
    in_trace(bookings)
    deadline = only_row(bookings)["deadline_at"]

    run_once(now=deadline - 30 * SECOND)
    run_once(now=deadline)
    server.shutdown()
    server.server_close()

    credentials = base64.b64encode(b"pk-lf-1:sk-lf-2").decode()
    assert server.received == [("/api/public/otel/v1/traces", f"Basic {credentials}")]
    assert only_row(bookings)["otel_exported"]


class CountingExporter(KeptExporter):
    """Counts export requests, as the backend would see them."""

    def __init__(self):
        super().__init__()
        self.requests = 0

    def export(self, spans):
        self.requests += 1
        return super().export(spans)


def test_a_batch_of_verdicts_is_one_export_request(bookings, monkeypatch):
    exporter = CountingExporter()
    monkeypatch.setattr(otel, "open_exporter", lambda: exporter)
    for _ in range(3):
        book_tool(writes=False)(room=4, start_time="10:00")
    in_trace(bookings)
    late = late_deadline(bookings.execute("SELECT * FROM verilays_actions LIMIT 1").fetchone())

    run_once(now=late + SECOND)  # the later rows' late deadlines are microseconds after the first's

    assert labels(exporter) == ["missing", "missing", "missing"]
    assert exporter.requests == 1
