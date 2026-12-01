from datetime import datetime, timezone

import psycopg
from psycopg.rows import dict_row

from verilays import parse_duration
from verilays.report import NEEDS_ATTENTION, attention_line

LIMIT = 50
MAX_LIMIT = 500

# A final verdict can't change any more. missing, ambiguous, expired and failed are final when set.
# mismatch and verified are final once the deadline passes; before it, a later check can still flip them.
FINAL = ("(a.status IN ('missing', 'ambiguous', 'expired', 'failed')"
         " OR (a.status IN ('mismatch', 'verified') AND a.deadline_at <= now()))")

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
    " unless include_pending is true: pending actions, and mismatch or verified before their deadline,"
    " can still change, so they are left out by default and an empty list doesn't mean nothing is in"
    " progress. With include_pending they come back with final: false. truncated is true when more"
    " rows matched than limit; there is no paging, so narrow the filters instead. When you show these"
    " actions to the user, include each one's reason and run_id (the trace id, to find the run in"
    " Langfuse), and its span_id (the tool call in that trace) when it isn't null."
)

SUMMARY_DESCRIPTION = (
    "How many actions each tool has in each status, e.g. {\"create_booking\": {\"mismatch\": {\"count\":"
    " 5, \"oldest_created_at\": \"...\"}, \"pending\": {\"count\": 1, \"oldest_created_at\": \"...\"},"
    " \"not_final\": 2}}. Use it to see at a glance whether anything is broken, then list_actions for the"
    " rows behind a count. It counts every matching action, pending ones included, so it has no limit."
    " Each count equals what list_actions returns with that status and tool, the same since, and"
    " include_pending true. A status whose actions have a diff (mismatch, ambiguous) also has by_field:"
    " for each field that differed, how many actions got it wrong and the newest one's example_action_id."
    " One field behind many failures is one problem; read the example with list_actions instead of all"
    " of them. An action with two wrong fields counts under both, so by_field can add up to more than"
    " count. oldest_created_at is when the oldest of them was recorded: an old one has been"
    " stuck a while, a recent one is a new problem. not_final is how many of the tool's actions can still"
    " change: pending ones, and mismatch or verified before their deadline. A mismatch counted in"
    " not_final may still turn verified, so don't report it as broken yet. since keeps only newer"
    " actions: a duration like \"10m\" or \"1h\", or an ISO timestamp such as \"2026-12-01T09:00:00Z\"."
    " An action older than since isn't counted at all, so to see how long something has been stuck, call"
    " without since. A duplicate that was verified is counted under verified; list_actions with no"
    " filters shows duplicates."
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
    """{tool: {status: {"count", "oldest_created_at", "by_field"?}, "not_final": count}} over every
    action, pending ones included. by_field is there only for a status with diffs."""
    conditions = ["TRUE"]
    values = []
    if since is not None:
        conditions.append("a.created_at >= %s")
        values.append(_since_time(since))
    where = " AND ".join(conditions)

    with connect_read_only(dsn) as conn:
        rows = conn.execute(
            "SELECT a.action_type AS tool, a.status, count(*) AS n, min(a.created_at) AS oldest,"
            f" count(*) FILTER (WHERE NOT {FINAL}) AS not_final"
            " FROM verilays_actions a"
            f" WHERE {where}"
            " GROUP BY a.action_type, a.status"
            " ORDER BY a.action_type, a.status",
            values,
        ).fetchall()
        # A diff that isn't an object (a custom verify= can return anything) has no field names.
        field_rows = conn.execute(
            "SELECT a.action_type AS tool, a.status, f.field, count(*) AS n,"
            " (array_agg(a.action_id ORDER BY a.created_at DESC))[1] AS example"
            " FROM verilays_actions a, jsonb_object_keys(a.evidence->'diff') AS f(field)"
            f" WHERE {where} AND jsonb_typeof(a.evidence->'diff') = 'object'"
            " GROUP BY a.action_type, a.status, f.field"
            " ORDER BY a.action_type, a.status, f.field",
            values,
        ).fetchall()

    counts = {}
    for row in rows:
        by_status = counts.setdefault(row["tool"], {"not_final": 0})
        by_status[row["status"]] = {"count": row["n"], "oldest_created_at": row["oldest"].isoformat()}
        by_status["not_final"] += row["not_final"]
    for row in field_rows:
        by_field = counts[row["tool"]][row["status"]].setdefault("by_field", {})
        by_field[row["field"]] = {"count": row["n"], "example_action_id": str(row["example"])}
    return counts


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
