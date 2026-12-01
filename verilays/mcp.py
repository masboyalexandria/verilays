import psycopg
from psycopg.rows import dict_row

from verilays.report import NEEDS_ATTENTION, attention_line

LIMIT = 50

# A final verdict can't change any more. missing, ambiguous, expired and failed are final when set.
# mismatch and verified are final once the deadline passes; before it, a later check can still flip them.
FINAL = ("(a.status IN ('missing', 'ambiguous', 'expired', 'failed')"
         " OR (a.status IN ('mismatch', 'verified') AND a.deadline_at <= now()))")

LIST_ACTIONS_DESCRIPTION = (
    "Actions that need attention, newest first, at most 50. Needs attention means status mismatch,"
    " missing, failed, expired, check_error or ambiguous, or a duplicate of an earlier action"
    " (duplicate_of set), even when verified. Only final verdicts are returned: a verdict still"
    " pending its deadline is left out, so an empty list doesn't mean nothing is in progress."
    " truncated is true when more than 50 rows matched. When you show these actions to the user,"
    " include each one's reason and run_id (the trace id, to find the run in Langfuse), and its"
    " span_id (the tool call in that trace) when it isn't null."
)


def connect_read_only(dsn):
    # Postgres refuses writes on this connection even if the DSN's user is allowed to write.
    return psycopg.connect(dsn, row_factory=dict_row, options="-c default_transaction_read_only=on")


def list_actions(dsn):
    """Final actions that need attention, newest first, at most LIMIT."""
    with connect_read_only(dsn) as conn:
        # seconds_after: attention_line's "duplicate of …, Ns later"; NULL when it isn't a duplicate.
        rows = conn.execute(
            f"SELECT a.*, {FINAL} AS final,"
            " extract(epoch FROM a.created_at - first.created_at) AS seconds_after"
            " FROM verilays_actions a"
            " LEFT JOIN verilays_actions first ON first.action_id = a.duplicate_of"
            f" WHERE (a.status = ANY(%s) OR a.duplicate_of IS NOT NULL) AND {FINAL}"
            " ORDER BY a.created_at DESC, a.action_id"
            " LIMIT %s",
            (NEEDS_ATTENTION, LIMIT + 1),
        ).fetchall()

    actions = [_shape(row) for row in rows[:LIMIT]]
    return {"actions": actions, "truncated": len(rows) > LIMIT}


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
    def list_actions_tool() -> dict:
        return list_actions(dsn)

    server.run()
