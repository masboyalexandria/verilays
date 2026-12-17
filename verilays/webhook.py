"""Sends each final failure, and each check the worker's config stopped, to the URL in VERILAYS_WEBHOOK_URL, as a JSON POST."""
import json
import urllib.request
from dataclasses import dataclass

from verilays.platforms import describe

ENV = "VERILAYS_WEBHOOK_URL"

# A down webhook must not hold up the worker for long.
TIMEOUT_SECONDS = 5

# What went wrong, said after "The <tool> tool ".
WHAT_HAPPENED = {
    "missing": "said it wrote a record to {system}, but we never found it there,"
               " even after checking past the deadline.",
    "mismatch": "said it wrote a record to {system}, but the record there doesn't match"
                " what the tool was expected to write.",
    "ambiguous": "wrote a record to {system} and we verified it, but it changed or disappeared afterwards."
                 " Someone else may have changed it.",
    "expired": "said it wrote a record to {system}, but we couldn't check it:"
               " the check kept failing until the deadline.",
    "check_error": "said it wrote a record to {system}, but we couldn't check it: the worker is set up wrong."
                   " Fix its settings and restart it; the check runs again then.",
}


def explain(row):
    """The failure as a message a person reads, e.g.
    "The create_booking tool said it wrote a record to postgres:bookings, but the record there doesn't match ..."
    then what we looked up, each field's expected and got, when it ran, and its trace.
    """
    tool_name = row["action_type"]
    what_happened = WHAT_HAPPENED[row["status"]].format(system=row["system"])
    lines = [f"The {tool_name} tool {what_happened}", ""]

    # describe()'s first line is the status sentence, already said above.
    evidence_lines = describe(row["status"], row["evidence"]).split("\n")[1:]
    lines.extend(evidence_lines)
    if row["checker_version"]:
        lines.append(f"Checked by verilays {row['checker_version']}")
    if row["error"]:
        lines.append(f"The check's last error: {row['error']}")

    arguments = ", ".join(f"{name}={value}" for name, value in (row["params"] or {}).items())
    if arguments:
        lines.append(f"Called with {arguments}")
    called_at = f"{row['created_at']:%Y-%m-%d %H:%M:%S %Z}"
    deadline = f"{row['deadline_at']:%Y-%m-%d %H:%M:%S %Z}"
    lines.append(f"Called at {called_at}, deadline {deadline}, checked {row['attempts']} times.")
    if row["run_id"]:
        lines.append(f"Trace {row['run_id']}, span {row['span_id']}")
    lines.append(f"Action {row['action_id']}")
    return "\n".join(lines)


def payload(row):
    """text explains the failure for a person (Slack shows it as the message);
    the other fields are for code. run_id and span_id are null outside a trace."""
    return {
        "text": explain(row),
        "action_id": row["action_id"],
        "tool_name": row["action_type"],
        "system": row["system"],
        "status": row["status"],
        "checker_version": row["checker_version"],
        "evidence": row["evidence"],
        "error": row["error"],
        "params": row["params"],
        "result": row["result"],
        "run_id": row["run_id"],
        "span_id": row["span_id"],
        "duplicate_of": row["duplicate_of"],
        "attempts": row["attempts"],
        "created_at": row["created_at"],
        "deadline_at": row["deadline_at"],
    }


def send(url, row):
    """POST the row's payload to url. Raises if the webhook doesn't answer with a 2xx in time."""
    # uuids and timestamps are sent as their str().
    body = json.dumps(payload(row), default=str).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
    # urlopen raises HTTPError on a non-2xx answer.
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
        pass
