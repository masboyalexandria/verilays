"""Sends each final verdict as an OTLP span, verilays.check, a child of the tool call's span.

The exporter comes from the worker's env vars:
  OTEL_EXPORTER_OTLP_*   the standard OTLP vars; the exporter reads them itself
  BRAINTRUST_API_KEY     sent to Braintrust, into the project in BRAINTRUST_PARENT
  LANGFUSE_SECRET_KEY    sent to Langfuse, with LANGFUSE_PUBLIC_KEY and LANGFUSE_BASE_URL
None set: nothing is exported.
"""
import base64
import logging
import os
import time

from verilays.platforms import describe

log = logging.getLogger(__name__)

SPAN_NAME = "verilays.check"

# GenAI semantic conventions, Development status, v1.41. Kept local: the semconv package
# only ships these names in its unstable _incubating module.
EVALUATION_RESULT_EVENT = "gen_ai.evaluation.result"
EVALUATION_NAME = "gen_ai.evaluation.name"
EVALUATION_SCORE_LABEL = "gen_ai.evaluation.score.label"
EVALUATION_SCORE_VALUE = "gen_ai.evaluation.score.value"
EVALUATION_EXPLANATION = "gen_ai.evaluation.explanation"

PASSING_STATUSES = {"verified", "verified_late"}

BRAINTRUST_ENDPOINT = "https://api.braintrust.dev/otel/v1/traces"
LANGFUSE_DEFAULT_BASE_URL = "https://cloud.langfuse.com"


def open_exporter():
    """The span exporter the env vars ask for, or None when none is set or it can't start.

    OTEL_EXPORTER_OTLP_* wins, then Braintrust, then Langfuse: one exporter, because a row
    is marked exported once, whichever backend took it.
    """
    otlp_set = any(name.startswith("OTEL_EXPORTER_OTLP_") for name in os.environ)
    braintrust_key = os.environ.get("BRAINTRUST_API_KEY")
    langfuse_secret_key = os.environ.get("LANGFUSE_SECRET_KEY")
    if not otlp_set and not braintrust_key and not langfuse_secret_key:
        return None

    try:
        # optional: pip install verilays[otel]
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError:
        log.warning("OTLP export is configured but verilays[otel] isn't installed, so no verdict spans are sent")
        return None

    if otlp_set:
        # Reads the OTEL_EXPORTER_OTLP_* vars itself.
        return OTLPSpanExporter()

    if braintrust_key:
        braintrust_parent = os.environ.get("BRAINTRUST_PARENT")
        if not braintrust_parent:
            log.warning("BRAINTRUST_API_KEY is set but BRAINTRUST_PARENT isn't (e.g. project_name:my-agent),"
                        " so no verdict spans are sent")
            return None
        headers = {"Authorization": f"Bearer {braintrust_key}", "x-bt-parent": braintrust_parent}
        return OTLPSpanExporter(endpoint=BRAINTRUST_ENDPOINT, headers=headers)

    langfuse_public_key = os.environ.get("LANGFUSE_PUBLIC_KEY")
    if not langfuse_public_key:
        log.warning("LANGFUSE_SECRET_KEY is set but LANGFUSE_PUBLIC_KEY isn't, so no verdict spans are sent")
        return None
    base_url = os.environ.get("LANGFUSE_BASE_URL", LANGFUSE_DEFAULT_BASE_URL).rstrip("/")
    endpoint = f"{base_url}/api/public/otel/v1/traces"
    credentials = base64.b64encode(f"{langfuse_public_key}:{langfuse_secret_key}".encode()).decode()
    return OTLPSpanExporter(endpoint=endpoint, headers={"Authorization": f"Basic {credentials}"})


def verdict_span(row):
    """The row's verdict as a finished span under the tool call's span (trace id = run_id,
    parent span id = span_id). The verdict is on the span and on a gen_ai.evaluation.result
    event: Braintrust turns the event into a score, other backends read the span.
    """
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
    from opentelemetry.trace import SpanContext, TraceFlags

    trace_id = int(row["run_id"], 16)
    sampled = TraceFlags(TraceFlags.SAMPLED)
    parent = SpanContext(trace_id, int(row["span_id"], 16), is_remote=True, trace_flags=sampled)
    span_id = RandomIdGenerator().generate_span_id()
    context = SpanContext(trace_id, span_id, is_remote=False, trace_flags=sampled)

    status = row["status"]
    evidence = dict(row["evidence"] or {})
    # A failed row was never checked, so it has no checker_version.
    if row["checker_version"]:
        evidence["checker_version"] = row["checker_version"]
    score_value = 1.0 if status in PASSING_STATUSES else 0.0
    attributes = {
        EVALUATION_NAME: "verilays",
        EVALUATION_SCORE_LABEL: status,
        EVALUATION_SCORE_VALUE: score_value,
        EVALUATION_EXPLANATION: describe(status, evidence),
    }

    now = time.time_ns()
    event = Event(EVALUATION_RESULT_EVENT, attributes=attributes, timestamp=now)
    # Resource.create reads OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES.
    resource = Resource.create({"service.name": "verilays"})
    return ReadableSpan(SPAN_NAME, context=context, parent=parent, resource=resource, attributes=attributes,
                        events=[event], start_time=now, end_time=now)
