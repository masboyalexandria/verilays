# Verilays v0 — design

Agreed 2026-11-19 in a grilling session. No code before this doc; this doc was the spec for v0, and is kept in step with the shipped behaviour where the two parted ways.

## Problem

Agents report success that didn't happen: the action never landed, landed with wrong values, landed twice, or was undone later. No error is raised. Traces show what the agent *did*; nothing shows what *happened* in the system of record.

## What v0 is

A Python SDK that wraps an agent's tool, records what the agent claimed, and later reads back from the customer's own system to classify the outcome. Deterministic only. Detect and report — no retries, no repairs.

The developer supplies the check (usually a recipe, sometimes a function). Verilays supplies everything around it: durable record of intent, scheduled rechecks, outcome classification, cross-run duplicate detection, and a report. (Like pytest: you write the assert, pytest runs and reports it.)

## The loop

1. `@verilays.action(...)` wraps the tool. Args are bound with `inspect.signature(...).bind` + `apply_defaults` → params.
2. The tool runs unchanged: its result is returned as-is, its exception is re-raised as-is.
3. The wrapper inserts one row (intent + result or error). That is all it does — no reads, no checks.
4. The worker does every check: on each pass it rechecks actions that are still `pending`, `verified` ones until their deadline (so an overwrite is caught), and `missing`/`mismatch` ones through the late window below.
5. `verilays report` prints counts and the rows needing attention.

## API

```python
import os
import verilays

verilays.init(os.environ["VERILAYS_DSN"])    # where Verilays keeps its own table

@verilays.action.postgres(
    table="bookings",
    lookup_field="id",                       # find the row where column id = result["id"]
    fields_to_compare=["start_time"],        # column start_time must = the start_time argument
    deadline="1m",                           # default: how long to keep looking before `missing`
    duplicate_window="5m",                   # default: see Duplicates below
)
def create_booking(book_id, start_time): ...
```

- A check is **required**. A tool worth wrapping is worth checking: a built-in system decorator (`action.postgres`, `action.mysql`, …) saves the lookup and compared fields on the row, so the worker needs no app code; a custom `verify(params, result, row) -> CheckResult` is the fallback for anything else.
- Sync and async tools.
- Durations: `Ns | Nm | Nh`.

CLI:
```
verilays worker --app myapp.tools --once
verilays worker --app myapp.tools --loop 5s
verilays report
```
`--app` imports the developer's module; the `@action` decorators register themselves by tool name. Built-in system checks are saved on the row and need no registration. A `verify=` row whose tool isn't registered is `check_error` (never `expired`): the error tells you to start the worker with `--app`, and restarting the worker moves `check_error` rows back to `pending` and checks them again.

## Statuses

| status | meaning |
|---|---|
| `pending` | not decided yet; checked again on each pass |
| `verified` | read-back matches |
| `verified_late` | read-back matches, but the write was first seen after the deadline, inside the late window (`late_by_seconds` in the evidence) |
| `mismatch` | record found, values differ (diff in evidence) |
| `missing` | `not_found` at the deadline; still rechecked through the late window, and final only when that ends |
| `ambiguous` | was verified, later changed or disappeared (`changed_after_verify`) |
| `failed` | the tool raised; the exception was re-raised unchanged. Nothing else is `failed` |
| `expired` | the check itself kept raising through the late window, so we never found out |
| `check_error` | the worker is set up wrong (a missing env var, an unregistered `verify=` tool); back to `pending` when the worker restarts |

Rules:
- A timeout or check error is "unknown", never `failed` and never `missing`: don't blame the agent for the checker.
- `not_found` stays `pending` until the deadline, then `missing` — not `failed`. (A delete check, `exists=False`, whose record is still there past the deadline is `mismatch`, not `missing`.)
- `verified` keeps being rechecked until the deadline so overwrites are caught; `verified` followed by any other check result ⇒ `ambiguous` (`changed_after_verify`).
- Otherwise the latest conclusive check wins (`mismatch`, then correct before the deadline ⇒ `verified`).
- At the deadline the status freezes, except `missing` and `mismatch`: they keep being checked
  through a late window (as long again after the deadline as the action had before it), and a
  correct write first seen in that window is `verified_late`, with `late_by_seconds` in the
  evidence. `verified_late` is its own column in the per-tool numbers, not a failure.

## Duplicates

Run B is a duplicate of run A when: same tool, the same `fields_to_compare` values, A not `failed`, and A's `created_at` within B's `duplicate_window` (default `5m`) before B. Only built-in system checks take part, and only when they compare at least one field. Detected by the worker on B's first check. Marked with `duplicate_of = A.action_id`; B's status is unchanged (it did land — it landed twice).

## Data model

One table, `verilays_actions`, created by `verilays.init()` with `CREATE TABLE IF NOT EXISTS`. Lives in any Postgres the customer points `dsn` at (need not be their app DB).

| column | type |
|---|---|
| `action_id` | uuid pk |
| `run_id` | text null — Langfuse/OTel trace id later, no migration |
| `action_type` | text |
| `system` | text (label) |
| `entity_key` | text null |
| `params` | jsonb |
| `result` | jsonb null |
| `error` | text null |
| `status` | text |
| `evidence` | jsonb null |
| `duplicate_of` | uuid null |
| `attempts` | int |
| `next_check_at` | timestamptz null |
| `deadline_at` | timestamptz |
| `notified` | bool — a final failure was sent to `VERILAYS_WEBHOOK_URL` |
| `cloud_sent` | bool — the current final verdict was sent to `VERILAYS_CLOUD_URL`; cleared if a sent `verified` turns `ambiguous`, so that verdict is sent too |
| `otel_exported` | bool — a final verdict in a trace was sent as an OTLP span (`verilays.check`) |
| `created_at`, `updated_at` | timestamptz |

Workers claim due rows with `FOR UPDATE SKIP LOCKED`, so several can run safely; one is the normal setup.

## Invariants

- Verilays breaking (store down, check bug) never breaks the tool: catch, log a warning, continue.
- No retries, no repairs.
- Nothing leaves the customer's environment in v0. Store, worker, and report are all local. Before anything ever leaves: default to status + ids only, and add redaction.
- Logging: log each decision and the number behind it.

## Report

Plain text to stdout:

```
                 verified  verified_late  pending  mismatch  missing  failed  expired  check_error  ambiguous
create_booking         12              0        1         1        1       2        0            0          1

Needs attention:
a3f… booking:42  mismatch   start_time: expected 10:00, found 11:00
b71… booking:57  missing    not found after 0:01:00
c09… booking:42  duplicate  same as a3f… (run 3 minutes earlier)
d22… booking:13  ambiguous  changed after verified: start_time 10:00 → 12:00
```

## Definition of done

pytest + Postgres via docker compose, one-command demo on a `bookings` table. Demo uses second-scale timings (e.g. late write at 30s, deadline 2m).

| scenario | injected | expected |
|---|---|---|
| happy path | row written | verified |
| silent no-op | success, nothing written | pending → missing at deadline, final after the late window |
| wrong values | different start_time | mismatch + diff evidence |
| late write | row appears 30s later | pending → verified on recheck |
| duplicate | two runs, same compared values inside `duplicate_window` | both verified, second has `duplicate_of` |
| overwritten | correct, then changed | verified → ambiguous (changed_after_verify) |
| tool raises | exception | failed, exception re-raised unchanged |
| store down | action store unavailable | tool still works, warning logged |

## Layout and stack

`verilays/{__init__,store,checks,scheduler,worker,report}.py`, `verilays/systems/postgres.py`, `examples/bookings_demo/`, `tests/`, `pyproject.toml`. Python 3.11+, psycopg 3, click. Any other dependency needs approval.

## Cut from v0

- Langfuse / OTel trace join (column reserved).
- LLM said-vs-did checks.
- Redaction hook (needed before anything leaves the env).
- SQLite store.
- `unchecked` status / coverage report (verify is required).
- Recipes other than `pg_row_matches` (Google Calendar is the likely next one).
- Migrations tooling.

## Decided outside the code

- Repo: this one, private. No push until the user says so.
- License: Apache 2.0 (team's final call). Reserve the `verilays` GitHub org name before going public.
