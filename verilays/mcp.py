from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from verilays import parse_duration
from verilays.report import NEEDS_ATTENTION, attention_line

LIMIT = 50
MAX_LIMIT = 500

# A final verdict can't change any more. verified_late, ambiguous, expired and failed are final when set.
# verified is final once the deadline passes. missing and mismatch are final once the late deadline
# passes (as long again after the deadline as the action had before it); before that, a later check
# can still find the write and make it verified_late.
FINAL = ("(a.status IN ('verified_late', 'ambiguous', 'expired', 'failed')"
         " OR (a.status = 'verified' AND a.deadline_at <= now())"
         " OR (a.status IN ('missing', 'mismatch')"
         "     AND a.deadline_at + (a.deadline_at - a.created_at) <= now()))")

LIST_ACTIONS_DESCRIPTION = (
    "Actions recorded by Verilays, newest first. With no filters it returns the actions that need"
    " attention: status mismatch, missing, failed, expired, check_error or ambiguous, or a duplicate"
    " of an earlier action (duplicate_of set), even when verified. When the user asks what failed or"
    " went wrong, they mean all of these, not only status failed: call without status. Status failed"
    " is narrower; it means the tool itself raised an error. Filters: status (a list of"
    " statuses, e.g. [\"verified\"]; replaces the needs-attention default), tool (only that tool's"
    " actions), run_id (only that run's actions, every status, so a run's verified actions come back too;"
    " status still narrows it), since (a duration like \"10m\" or \"1h\", or an ISO timestamp such as"
    " \"2026-12-01T09:00:00Z\"), limit (default 50, at most 500). Only final verdicts are returned"
    " unless include_pending is true: pending actions, mismatch or verified before their deadline, and"
    " missing or mismatch inside the late window after it (they can still turn verified_late),"
    " can still change, so they are left out by default and an empty list doesn't mean nothing is in"
    " progress. With include_pending they come back with final: false. truncated is true when more"
    " rows matched than limit; there is no paging, so narrow the filters instead. When you show these"
    " actions to the user, include each one's reason and run_id (the trace id, to find the run in"
    " Langfuse), and its span_id (the tool call in that trace) when it isn't null. checker_version is"
    " the version of Verilays that produced the verdict, so it can be re-audited against the rules"
    " that made it."
)

SUMMARY_DESCRIPTION = (
    "What each tool's actions came to, e.g. {\"create_booking\": {\"needs_attention\": {\"missing\":"
    " {\"count\": 2, \"oldest\": \"2d 7h ago\"}, \"mismatch\": {\"count\": 5, \"oldest\": \"40m ago\","
    " \"by_field\": {\"room\": {\"count\": 5, \"failing_since\": \"40m ago\","
    " \"failing_since_at\": \"2026-12-01T09:20:00+00:00\", \"example_action_id\": \"...\"}}}}, \"previous_window\":"
    " {\"mismatch\": 0}, \"verified\": 40, \"verified_late\": 2,"
    " \"still_checking\": {\"pending\": 1, \"mismatch\": 1},"
    " \"systems\": [\"postgres\"]}}. Every action is counted once, in needs_attention, verified,"
    " verified_late or still_checking."
    " needs_attention: final verdicts that went wrong, by status; each count equals what list_actions"
    " returns with that status and tool and the same since. oldest is how long ago the oldest of a status"
    " was recorded: hours or days means it has been stuck, minutes means a new problem. by_field, on a"
    " status whose actions have a diff, says which fields differed: how many actions got each one wrong,"
    " and the newest one's example_action_id. One field behind many failures is one problem; an action"
    " with two wrong fields counts under both. failing_since is when the field's current run of failures"
    " began: its first failure after the last action where it matched, looked up beyond since. It is"
    " counted per field, so a field that broke 40m ago shows 40m even while another field on the tool has"
    " failed all week. null means the field has matched since, so it's fixed. failing_since_at is the same"
    " moment as a timestamp; quote that one later, since \"40m ago\" goes stale."
    " previous_window, only with since: the needs_attention counts of the window just before, as long as"
    " this one (for \"1h\", the hour before that)."
    " verified: final verdicts that checked out by their deadline."
    " verified_late: final verdicts that checked out after their deadline, inside the late window"
    " (as long again after the deadline as the action had before it). The write landed, just slowly:"
    " not a failure, and counted apart from verified so a slow tool shows up as slow."
    " still_checking: actions whose verdict can still change, by status (pending, check_error,"
    " mismatch or verified before their deadline, and missing or mismatch inside their late window);"
    " a mismatch here may still turn verified, and a missing or mismatch in its late window may still"
    " turn verified_late, so neither is broken yet."
    " While the checker is stalled, still_checking also carries oldest_overdue (how long the oldest"
    " pending action has waited past the point where checking should have finished), overdue_count,"
    " and checker_heartbeat_age (how long since the worker last ran a check cycle; null when it"
    " never has). A heartbeat age as old as oldest_overdue means the worker stopped cycling; a"
    " fresh heartbeat with a growing oldest_overdue means the checks themselves keep failing, for"
    " example the checked database is down. Either way the checker is not producing verdicts, so"
    " say that instead of reporting a clean window. These three keys are absent when healthy."
    " systems: where the tool's actions were checked (postgres, google_calendar, or a custom check's"
    " system name)."
    " When you report to the user: lead with each tool's needs_attention and compare it with"
    " previous_window (5 mismatches against 0 before means something just broke, 5 against 5 is how it"
    " usually is, problems only in previous_window mean the tool recovered); name the by_field field as"
    " the likely cause, new breaks (recent failing_since) before old ones; say when oldest is old; when several tools on the same system fail the same way,"
    " say the check on that system is the likely cause; and mention still_checking so an empty"
    " needs_attention isn't read as all clear."
    " since keeps only newer actions: a duration like \"10m\" or \"1h\", or an ISO timestamp such as"
    " \"2026-12-01T09:00:00Z\". An action older than since (and its window before) isn't counted at all,"
    " so to see how long something has been stuck, call without since. A duplicate that was verified is"
    " counted under verified; list_actions with no filters shows duplicates."
)


def connect_read_only(dsn):
    # Postgres refuses writes on this connection even if the DSN's user is allowed to write.
    return psycopg.connect(dsn, row_factory=dict_row, options="-c default_transaction_read_only=on")


def list_actions(dsn, status=None, tool=None, run_id=None, since=None, include_pending=False, limit=LIMIT):
    """Actions newest first, at most `limit`. With no filters: final verdicts that need attention."""
    if not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a whole number of at least 1, got {limit!r}")
    limit = min(limit, MAX_LIMIT)

    if status is None and run_id is not None:
        # A run is asked for whole, verified actions included.
        conditions = []
        values = []
    elif status is None:
        conditions = ["(a.status = ANY(%s) OR a.duplicate_of IS NOT NULL)"]
        values = [NEEDS_ATTENTION]
    else:
        conditions = ["a.status = ANY(%s)"]
        values = [status]
    if tool is not None:
        conditions.append("a.action_type = %s")
        values.append(tool)
    if run_id is not None:
        conditions.append("a.run_id = %s")
        values.append(run_id)
    if since is not None:
        conditions.append("a.created_at >= %s")
        values.append(_since_time(since))
    if not include_pending:
        conditions.append(FINAL)
    where = " AND ".join(conditions)

    with connect_read_only(dsn) as conn:
        # seconds_after: attention_line's "duplicate of …, Ns later"; NULL when it isn't a duplicate.
        rows = conn.execute(
            f"SELECT a.*, {FINAL} AS final,"
            " extract(epoch FROM a.created_at - first.created_at) AS seconds_after"
            " FROM verilays_actions a"
            " LEFT JOIN verilays_actions first ON first.action_id = a.duplicate_of"
            f" WHERE {where}"
            " ORDER BY a.created_at DESC, a.action_id"
            " LIMIT %s",
            (*values, limit + 1),
        ).fetchall()

    actions = [_shape(row) for row in rows[:limit]]
    return {"actions": actions, "truncated": len(rows) > limit}


def summary(dsn, since=None):
    """{tool: {"needs_attention": {status: {"count", "oldest", "by_field"?}}, "verified": n,
    "verified_late": n, "still_checking": {status: n, "oldest_overdue"?, "overdue_count"?,
    "checker_heartbeat_age"?}, "systems": [...], "previous_window"?: {status: n}}}, each action
    counted once. by_field is there only for diffs; previous_window only with since; the three
    stall keys only while that tool's oldest pending action is past its late deadline by the
    stall threshold."""
    if since is None:
        where, current, values = "TRUE", "TRUE", {}
    else:
        # The previous window is as long as this one and ends where it starts.
        where = "a.created_at >= %(start)s - (now() - %(start)s)"
        current = "a.created_at >= %(start)s"
        values = {"start": _since_time(since)}

    with connect_read_only(dsn) as conn:
        rows = conn.execute(
            f"SELECT a.action_type AS tool, a.status, {FINAL} AS final, {current} AS current, count(*) AS n,"
            " now() - min(a.created_at) AS age, array_agg(DISTINCT a.system) AS systems"
            " FROM verilays_actions a"
            f" WHERE {where}"
            " GROUP BY a.action_type, a.status, final, current"
            " ORDER BY a.action_type, a.status",
            values,
        ).fetchall()
        # One row per field in a final failure's diff inside since, with when its current run of failures began.
        # failing_since looks over all history: a field failing all week must not start at the window's edge.
        # A field matched when the check compared it (fields_to_compare or expected) and it isn't in the diff.
        # A custom verify= check saves no compared fields, so its fields never match: the first failure counts.
        # A diff that isn't an object (a custom verify= can return anything) has no field names.
        field_rows = conn.execute(
            "WITH outcomes AS ("
            "  SELECT a.action_type AS tool, a.status, f.field, a.created_at,"
            "   a.status NOT IN ('verified', 'verified_late')"
            "    AND jsonb_typeof(a.evidence->'diff') = 'object'"
            "    AND a.evidence->'diff' ? f.field AS failed"
            "  FROM verilays_actions a, jsonb_object_keys("
            "   coalesce(a.\"check\"->'fields_to_compare', '{}')"
            "   || coalesce(nullif(a.\"check\"->'expected', 'null'), '{}')"
            "   || CASE WHEN jsonb_typeof(a.evidence->'diff') = 'object' THEN a.evidence->'diff' ELSE '{}' END"
            "  ) AS f(field)"
            f"  WHERE {FINAL}"
            "),"
            # Only verified, verified_late and mismatch compared the fields; a missing action compared nothing.
            " last_match AS ("
            "  SELECT tool, field, max(created_at) AS at FROM outcomes"
            "  WHERE NOT failed AND status IN ('verified', 'verified_late', 'mismatch') GROUP BY tool, field"
            "),"
            " failing_since AS ("
            "  SELECT o.tool, o.field, min(o.created_at) AS at FROM outcomes o"
            "  LEFT JOIN last_match m ON m.tool = o.tool AND m.field = o.field"
            "  WHERE o.failed AND (m.at IS NULL OR o.created_at > m.at) GROUP BY o.tool, o.field"
            ")"
            " SELECT a.action_type AS tool, a.status, f.field, count(*) AS n,"
            " (array_agg(a.action_id ORDER BY a.created_at DESC))[1] AS example,"
            " min(s.at) AS failing_since_at, now() - min(s.at) AS failing_since_age"
            " FROM verilays_actions a CROSS JOIN jsonb_object_keys(a.evidence->'diff') AS f(field)"
            " LEFT JOIN failing_since s ON s.tool = a.action_type AND s.field = f.field"
            f" WHERE {where} AND {current} AND {FINAL} AND a.status NOT IN ('verified', 'verified_late')"
            " AND jsonb_typeof(a.evidence->'diff') = 'object'"
            " GROUP BY a.action_type, a.status, f.field"
            " ORDER BY a.action_type, a.status, f.field",
            values,
        ).fetchall()

        # The stall signal per tool: the oldest pending action past its late deadline
        # (deadline_at + (deadline_at - created_at)). Age is measured from the late deadline,
        # because inside the late window a pending action is legitimately still being checked.
        overdue_rows = conn.execute(
            "SELECT a.action_type AS tool, count(*) AS n,"
            " now() - min(a.deadline_at + (a.deadline_at - a.created_at)) AS age"
            " FROM verilays_actions a"
            " WHERE a.status = 'pending'"
            "  AND a.deadline_at + (a.deadline_at - a.created_at) <= now()"
            " GROUP BY a.action_type",
        ).fetchall()
        # The worker heartbeat splits "checker stopped" from "checks keep failing".
        # Stores created before the stall alert have no state table yet; treat as never ran.
        heartbeat = None
        if conn.execute("SELECT to_regclass('verilays_checker_state') AS t").fetchone()["t"]:
            row = conn.execute(
                "SELECT last_check_cycle_at, now() - last_check_cycle_at AS age"
                " FROM verilays_checker_state WHERE id = 1"
            ).fetchone()
            if row and row["last_check_cycle_at"]:
                heartbeat = row["age"]

    tools = {}
    for row in rows:
        if row["tool"] not in tools:
            tools[row["tool"]] = {"needs_attention": {}, **({"previous_window": {}} if since else {}),
                                  "verified": 0, "verified_late": 0, "still_checking": {}, "systems": []}
        tool = tools[row["tool"]]
        tool["systems"] = sorted(set(tool["systems"]) | set(row["systems"]))
        if not row["current"]:
            if row["final"] and row["status"] not in ("verified", "verified_late"):
                tool["previous_window"][row["status"]] = row["n"]
        elif not row["final"]:
            tool["still_checking"][row["status"]] = row["n"]
        elif row["status"] in ("verified", "verified_late"):
            tool[row["status"]] = row["n"]
        else:
            tool["needs_attention"][row["status"]] = {"count": row["n"], "oldest": _ago(row["age"])}
    for row in field_rows:
        by_field = tools[row["tool"]]["needs_attention"][row["status"]].setdefault("by_field", {})
        # None when the field has matched since its last failure: it's fixed.
        started = row["failing_since_at"]
        by_field[row["field"]] = {
            "count": row["n"],
            "failing_since": _ago(row["failing_since_age"]) if started else None,
            "failing_since_at": started.isoformat() if started else None,
            "example_action_id": str(row["example"]),
        }
    threshold = _stall_threshold()
    for row in overdue_rows:
        # Only while stalled: an overdue age under the threshold is a slow check, not a stall,
        # and a healthy summary must not read as one.
        if row["tool"] in tools and row["age"] >= threshold:
            still = tools[row["tool"]]["still_checking"]
            still["oldest_overdue"] = _ago(row["age"])
            still["overdue_count"] = row["n"]
            still["checker_heartbeat_age"] = _ago(heartbeat) if heartbeat is not None else None
    return tools


def _stall_threshold():
    """The same stall threshold the alert uses, so the summary and the alert agree."""
    from verilays import stall

    return stall.threshold_from_env()


def _ago(age):
    """timedelta(days=2, hours=7, minutes=5) → "2d 7h ago": the two largest units that aren't zero."""
    seconds = max(int(age.total_seconds()), 0)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    parts = [f"{n}{unit}" for n, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (seconds, "s")) if n]
    return " ".join(parts[:2] or ["0s"]) + " ago"


def _since_time(since):
    """"1h" → an hour ago. An ISO timestamp is taken as is, in UTC when it has no zone."""
    try:
        return datetime.now(timezone.utc) - parse_duration(since)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(since)
    except (TypeError, ValueError):
        raise ValueError(f"since must be a duration like '1h' or an ISO timestamp, got {since!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def _shape(row):
    evidence = row["evidence"] or {}
    duplicate_of = row["duplicate_of"]
    return {
        "action_id": str(row["action_id"]),
        "tool": row["action_type"],
        "status": row["status"],
        "final": row["final"],
        "checker_version": row["checker_version"],
        "reason": attention_line(row),
        "diff": evidence.get("diff"),
        "params": row["params"],
        "run_id": row["run_id"],
        "span_id": row["span_id"],
        "duplicate_of": str(duplicate_of) if duplicate_of else None,
        "created_at": row["created_at"].isoformat(),
    }


def serve(dsn):
    """Run the MCP server on stdio until the client closes it."""
    from mcp.server.mcpserver import MCPServer  # optional: pip install verilays[mcp]
    from mcp.types import ToolAnnotations

    server = MCPServer("verilays")

    @server.tool(name="list_actions", description=LIST_ACTIONS_DESCRIPTION,
                 annotations=ToolAnnotations(read_only_hint=True))
    def list_actions_tool(status: list[str] | None = None, tool: str | None = None, run_id: str | None = None,
                          since: str | None = None, include_pending: bool = False, limit: int = LIMIT) -> dict:
        return list_actions(dsn, status=status, tool=tool, run_id=run_id, since=since,
                            include_pending=include_pending, limit=limit)

    @server.tool(name="summary", description=SUMMARY_DESCRIPTION,
                 annotations=ToolAnnotations(read_only_hint=True))
    def summary_tool(since: str | None = None) -> dict:
        return summary(dsn, since=since)

    server.run()
