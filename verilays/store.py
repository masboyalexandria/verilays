import datetime
import json
from functools import partial
import logging

import psycopg
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)

CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS verilays_actions (
    action_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id text,
    span_id text,
    action_type text NOT NULL,
    system text NOT NULL,
    entity_key text,
    params jsonb NOT NULL,
    result jsonb,
    error text,
    status text NOT NULL,
    evidence jsonb,
    "check" jsonb,
    checker_version text,
    duplicate_of uuid,
    attempts int NOT NULL DEFAULT 0,
    next_check_at timestamptz,
    deadline_at timestamptz NOT NULL,
    notified boolean NOT NULL DEFAULT false,
    otel_exported boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""

# The duplicate lookup reads one tool's rows from the last duplicate_window.
CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS verilays_actions_type_created ON verilays_actions (action_type, created_at)
"""

# Stores created before checker_version existed get the column; verdicts already stored keep NULL.
ADD_CHECKER_VERSION = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS checker_version text
"""

# Stores created before the OTLP export existed get the column; their final rows are then exported once.
ADD_OTEL_EXPORTED = """
ALTER TABLE verilays_actions ADD COLUMN IF NOT EXISTS otel_exported boolean NOT NULL DEFAULT false
"""

# One row: when the worker last ran a check cycle, and the current stall episode (see stall.py).
# Stores created before the stall alert existed get the table on the next init.
CREATE_CHECKER_STATE = """
CREATE TABLE IF NOT EXISTS verilays_checker_state (
    id int PRIMARY KEY CHECK (id = 1),
    last_check_cycle_at timestamptz,
    stall_started_at timestamptz,
    stall_alerted boolean NOT NULL DEFAULT false
)
"""

# Non-JSON values (dates, Decimals, ...) are stored as their str().
_jsonb = partial(Jsonb, dumps=partial(json.dumps, default=str))


def create_table(dsn):
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(CREATE_TABLE)
            conn.execute(CREATE_INDEX)
            conn.execute(ADD_CHECKER_VERSION)
            conn.execute(ADD_OTEL_EXPORTED)
            conn.execute(CREATE_CHECKER_STATE)
    except Exception as e:
        log.warning("failed to create verilays tables: %s", e)

def insert_action(dsn, action_type, system, params, result, deadline=datetime.timedelta(minutes=1),
                  status="pending", error=None, check=None, run_id=None, span_id=None):
    # shortcut: one connection per call; add a pool if tool-call latency shows it.
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute(
            """INSERT INTO verilays_actions
               (action_type, system, params, result, status, next_check_at, deadline_at, error, "check", run_id, span_id)
               VALUES (%s, %s, %s, %s, %s, now(), now() + %s, %s, %s, %s, %s)""",
            (action_type, system, _jsonb(params), _jsonb(result), status, deadline, error,
             _jsonb(check) if check else None, run_id, span_id),
        )
