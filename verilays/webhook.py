"""Sends each final failure to the URL in VERILAYS_WEBHOOK_URL, as a JSON POST."""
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
    _post(url, payload(row))


def stall_payload(event):
    """A checker_stalled event: text says what stopped, the other fields are for code.

    event keys: overdue_count, oldest_overdue_seconds, threshold_seconds, stall_started_at,
    last_check_cycle_at (None when the worker has never run), likely_cause
    ("worker_not_cycling" or "checks_failing"), checker_version, and test (True for a
    delivery-path test event, which is not a real stall).
    """
    overdue = _duration(event["oldest_overdue_seconds"])
    if event["test"]:
        text = ("This is a test checker_stalled event from Verilays, sent to check that stall"
                " alerts reach this webhook. No stall is happening.")
    elif event["likely_cause"] == "worker_not_cycling":
        heartbeat = event["heartbeat_age_seconds"]
        last_cycle = ("has never run a check cycle" if heartbeat is None
                      else f"last ran a check cycle {_duration(heartbeat)} ago")
        text = (f"The Verilays checker looks stopped: {event['overdue_count']} action(s) are still"
                f" waiting for a verdict, the oldest {overdue} past the point where checking"
                f" should have finished. The worker {last_cycle}, so it has likely crashed,"
                " been stopped, or its scheduler is off. Until it runs again, no verdicts"
                " arrive, and silence looks like everything passed.")
    else:
        text = (f"The Verilays checker is running but its checks keep failing:"
                f" {event['overdue_count']} action(s) are still waiting for a verdict, the"
                f" oldest {overdue} past the point where checking should have finished, while"
                f" the worker last ran a check cycle"
                f" {_duration(event['heartbeat_age_seconds'])} ago. The system being checked"
                " (for example its database) is the likely cause, not the worker.")
    return {
        "event": "checker_stalled",
        "test": event["test"],
        "text": text,
        "overdue_count": event["overdue_count"],
        "oldest_overdue_seconds": event["oldest_overdue_seconds"],
        "threshold_seconds": event["threshold_seconds"],
        "stall_started_at": event["stall_started_at"],
        "last_check_cycle_at": event["last_check_cycle_at"],
        "likely_cause": event["likely_cause"],
        "checker_version": event["checker_version"],
    }


def send_stall(url, event):
    """POST a checker_stalled event to url. Raises if the webhook doesn't answer 2xx in time."""
    _post(url, stall_payload(event))


def _duration(seconds):
    """90 → "1m 30s": the two largest units that aren't zero, like the MCP summary's ages."""
    seconds = max(int(seconds), 0)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = [f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")) if n]
    return " ".join(parts[:2] or ["0s"])


def _post(url, body):
    # uuids and timestamps are sent as their str().
    data = json.dumps(body, default=str).encode()
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
    # urlopen raises HTTPError on a non-2xx answer.
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
        pass
