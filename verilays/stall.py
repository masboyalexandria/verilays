"""Alerts when the checker itself stops, keyed on expected work instead of traffic.

Every action is stored pending with a deadline, and a running checker moves it to a final
status by its late deadline (twice the deadline, from creation; see worker._late_deadline).
A pending action older than that can only mean the checker is not finishing its work, so the
age of the oldest such action is the stall signal: it needs no traffic, and a quiet period
with nothing pending correctly fires nothing.

The worker writes a heartbeat (last_check_cycle_at) every pass, even when nothing is pending.
A stale heartbeat with overdue actions means the worker stopped cycling; a fresh heartbeat
with overdue actions means the checks themselves keep failing (for example the checked
database is down). The alert carries both, so the two are not confused.

One alert per stall episode: the episode is recorded in verilays_checker_state, and it clears
only once no pending action is past its late deadline any more, so a slow drain doesn't flap.
"""
import logging
import os

import verilays
from verilays import webhook
from verilays.checks import CHECKER_VERSION

log = logging.getLogger("verilays")

THRESHOLD_ENV = "VERILAYS_STALL_THRESHOLD"
DEFAULT_THRESHOLD = "5m"

# A pending action is overdue once its late deadline passes: deadline_at + (deadline_at - created_at).
_OVERDUE = "status = 'pending' AND deadline_at + (deadline_at - created_at) <= %s"


def threshold_from_env():
    """How far past the late deadline the oldest pending action may get before it is a stall."""
    return verilays.parse_duration(os.environ.get(THRESHOLD_ENV, DEFAULT_THRESHOLD))


def record_cycle(conn, now):
    """Write the worker heartbeat: this pass ran at `now`, whatever it found."""
    conn.execute(
        "INSERT INTO verilays_checker_state (id, last_check_cycle_at) VALUES (1, %s)"
        " ON CONFLICT (id) DO UPDATE SET last_check_cycle_at = EXCLUDED.last_check_cycle_at",
        (now,),
    )


def evaluate(conn, now, threshold):
    """The stall state at `now`: stalled, how many actions are overdue, how old the oldest is.

    Age is measured from the late deadline, not the deadline: inside the late window a
    pending action is legitimately still being checked, so ageing from the deadline would
    false-alarm on every late-but-correct write.
    """
    row = conn.execute(
        f"SELECT count(*) AS n, min(deadline_at + (deadline_at - created_at)) AS oldest_late"
        f" FROM verilays_actions WHERE {_OVERDUE}",
        (now,),
    ).fetchone()
    state = _state(conn)
    heartbeat = state["last_check_cycle_at"] if state else None
    heartbeat_age = (now - heartbeat).total_seconds() if heartbeat else None
    oldest_age = (now - row["oldest_late"]).total_seconds() if row["oldest_late"] else None
    return {
        "stalled": oldest_age is not None and oldest_age >= threshold.total_seconds(),
        "overdue_count": row["n"],
        "oldest_overdue_seconds": int(oldest_age) if oldest_age is not None else None,
        "last_check_cycle_at": heartbeat,
        "heartbeat_age_seconds": int(heartbeat_age) if heartbeat_age is not None else None,
        # A worker that never ran has no heartbeat; that is not cycling either.
        "likely_cause": "worker_not_cycling"
        if heartbeat_age is None or heartbeat_age >= threshold.total_seconds()
        else "checks_failing",
        "stall_started_at": state["stall_started_at"] if state else None,
        "stall_alerted": state["stall_alerted"] if state else False,
    }


def check_and_alert(conn, now, threshold, url):
    """Evaluate the stall state, send one checker_stalled alert per episode, and record it.

    Returns the evaluation. The alert is sent before the episode is marked alerted, so a
    down webhook leaves the episode unalerted and the next evaluation tries again, the same
    retry shape as the verdict webhook. With no webhook URL the episode is still recorded,
    so configuring one later sends the alert for a stall already in progress.
    """
    state = evaluate(conn, now, threshold)
    if state["stalled"]:
        started = state["stall_started_at"] or now
        if not state["stall_alerted"] and url:
            event = {**state, "stall_started_at": started,
                     "threshold_seconds": int(threshold.total_seconds()),
                     "checker_version": CHECKER_VERSION, "test": False}
            try:
                webhook.send_stall(url, event)
            except Exception as e:
                log.warning("checker_stalled alert not sent to the webhook, retrying next check: %r", e)
                _save_episode(conn, started, alerted=False)
                return {**state, "stall_started_at": started}
            log.warning("checker stalled: %d overdue action(s), oldest %ss past its late deadline"
                        " (%s); alert sent", state["overdue_count"],
                        state["oldest_overdue_seconds"], state["likely_cause"])
            _save_episode(conn, started, alerted=True)
            return {**state, "stall_started_at": started, "stall_alerted": True}
        _save_episode(conn, started, alerted=state["stall_alerted"])
        return {**state, "stall_started_at": started}
    if state["overdue_count"] == 0 and (state["stall_started_at"] or state["stall_alerted"]):
        # Cleared only when nothing is past its late deadline: between the late deadline and
        # the threshold the episode stays open, so a backlog draining slowly doesn't flap.
        _save_episode(conn, None, alerted=False)
        log.info("checker stall cleared: no overdue actions")
        return {**state, "stall_started_at": None, "stall_alerted": False}
    return state


def test_event(threshold):
    """A checker_stalled event marked as a test, for checking the delivery path only."""
    return {
        "overdue_count": 0,
        "oldest_overdue_seconds": 0,
        "threshold_seconds": int(threshold.total_seconds()),
        "stall_started_at": None,
        "last_check_cycle_at": None,
        "heartbeat_age_seconds": 0,
        "likely_cause": "worker_not_cycling",
        "checker_version": CHECKER_VERSION,
        "test": True,
    }


def _state(conn):
    return conn.execute(
        "SELECT last_check_cycle_at, stall_started_at, stall_alerted"
        " FROM verilays_checker_state WHERE id = 1"
    ).fetchone()


def _save_episode(conn, started, alerted):
    conn.execute(
        "INSERT INTO verilays_checker_state (id, stall_started_at, stall_alerted) VALUES (1, %s, %s)"
        " ON CONFLICT (id) DO UPDATE SET stall_started_at = EXCLUDED.stall_started_at,"
        " stall_alerted = EXCLUDED.stall_alerted",
        (started, alerted),
    )


def age_past_late_deadline(now, created_at, deadline_at):
    """Seconds `now` is past an action's late deadline (negative inside the late window)."""
    late = deadline_at + (deadline_at - created_at)
    return (now - late).total_seconds()
