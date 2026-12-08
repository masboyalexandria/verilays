<img width="2256" height="382" alt="cover-company_1" src="https://github.com/user-attachments/assets/ae9509c8-b8d8-4608-b3df-6971618f8da5" />

# Verilays

An agent's "done" is a self-report. Verilays is an open-source tool that checks your database to see if what the agent claimed actually happened.

![The agent said ok four times. The database has no row, the wrong time, two rows, and a row that moved. Verilays marks each one.](https://raw.githubusercontent.com/yinoni/verilays/main/docs/assets/demo.gif)

**Try it in about a minute.** You need only Docker:

```
git clone https://github.com/yinoni/verilays && cd verilays
docker compose run --build --rm demo
```

**Add it to your agent:**

```
pip install verilays
```

[Run it on your servers](#run-it-on-your-servers) · [Use it on your agent](#use-it-on-your-agent) · [How it works](#how-it-works) · [Statuses](#statuses) · [What's next](#whats-next) · [Demo](#demo)

Your agent tells a customer "you're booked for Tuesday at 10:00". The tool returned success, the trace looks fine, and nothing reached the database. Or it landed at 11:00. Or it landed twice. Verilays records what each tool claimed, reads the record back from your own database, and tells you which of these happened.

```
                verified  mismatch  missing  failed  ambiguous
create_booking         4         1        1       1          1

Needs attention
e54edf4d  missing      room=noop start_time=10:00  not found after 0:00:40
75a021a2  mismatch     room=wrong start_time=10:00  start_time: expected 10:00, got 11:00:00
6b909e47  duplicate    room=dup start_time=10:00  duplicate of 1a88226b, 0s later
496a4779  ambiguous    room=overwritten start_time=10:00  changed after verified: start_time 10:00 → 12:00:00
970b8ac4  failed       room=raises start_time=10:00  RuntimeError('booking API down')
```

That's real output from the [demo](#demo).

## Run it on your servers

Two containers: a Postgres for the action store, and the worker. Download the compose file and `.env` into a new folder, so nothing of yours is overwritten:

```
mkdir verilays && cd verilays
curl -O https://raw.githubusercontent.com/yinoni/verilays/main/deploy/docker-compose.yml
curl -o .env https://raw.githubusercontent.com/yinoni/verilays/main/.env.example
```

In `.env`, set `VERILAYS_POSTGRES` to the database your tools write to:

```
VERILAYS_POSTGRES=postgresql://readonly:password@your-db-host:5432/shop
```

If your agent already has the URL in a variable such as `DATABASE_URL`, pass its name, `url_env="DATABASE_URL"` (not `os.environ["DATABASE_URL"]`), to `action.postgres` and give the worker that variable instead. Only the variable's name is saved, never the URL. The worker still opens it read-only.

Start it, and check the worker can read the store:

```
docker compose up -d
docker compose exec verilays-worker verilays report
```

The worker runs `ghcr.io/yinoni/verilays:latest`. In production, pin a version, like `:v0.0.9`, in the file. To upgrade: `docker compose pull && docker compose up -d`.

To use a Postgres you already run as the store, drop the `postgres` service and point both the worker and your agent at it. Inside the container, `localhost` is the container itself: a database on the host is `host.docker.internal` (on Linux, also add `extra_hosts: ["host.docker.internal:host-gateway"]` to the worker).

With a custom `verify=` check, the worker needs your code and its packages, so run it next to your agent instead of in this container. See [Not Postgres or MySQL?](#not-postgres-or-mysql).

## Use it on your agent

**Let your coding agent do it.** Add the skill, then ask Claude Code, Cursor or Codex to add Verilays to your agent:

```
npx skills add yinoni/verilays
```

Or, after `pip install verilays`, run `verilays skill` in your project. It copies the skill to `.agents/skills/verilays`, where Codex, Cursor and most agents look. Claude Code reads only `.claude/skills`, so for Claude Code run `verilays skill --claude`.

Or by hand, with the store and worker [running](#run-it-on-your-servers):

**1. Install it** in your agent:

```
pip install verilays
```

**2. Tell your agent where the store is.** In your agent's environment:

```
VERILAYS_DSN=postgresql://verilays:verilays@localhost:5433/verilays
```

Use the server's host instead of `localhost` when the agent runs on another machine.

**3. Wrap the tool.** For a tool that inserts into a Postgres table:

```python
import os
import verilays

verilays.init(os.environ["VERILAYS_DSN"])

@verilays.action.postgres(table="orders", lookup_field="id",
                          fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a MySQL table, the same shape with `action.mysql`, and the worker reads its connection URL from `VERILAYS_MYSQL` (or `VERILAYS_MYSQL_<DB>` when you pass `db=`, or your own variable's name with `url_env=`):

```python
@verilays.action.mysql(table="orders", lookup_field="id",
                       fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"id": new_id}
```

For a Google Calendar event, use `action.google_calendar`:

```python
@verilays.action.google_calendar(fields_to_compare=["start", "attendee_email"], deadline="2m")
def book_meeting(start, attendee_email):
    ...
```

Give the worker `VERILAYS_GOOGLE_CALENDAR` (the calendar's id) and `GOOGLE_APPLICATION_CREDENTIALS` (a service account's key file; in Docker, mount it into the worker). Share the calendar with that service account. Verilays asks Google for read-only access. `start` needs a timezone, such as `2026-12-01T09:00:00+02:00`. Without an event id, a booking at the wrong time reads as `missing`; to get `mismatch` with the diff, return `{"event_id": ...}` and add `lookup_field="event_id"`.

**A tool that writes more than once**, like an order row and an inventory update: put the decorator on each function that writes, not on the tool. Each write gets its own check, so a stale inventory row shows up even when the order is fine.

```python
@tool
def place_order(product_id, quantity):
    order_id = insert_order(product_id, quantity)
    set_stock(product_id, get_stock(product_id) - quantity)
    return order_id

@verilays.action.postgres(table="orders", lookup_field="id", fields_to_compare=["product_id", "quantity"])
def insert_order(product_id, quantity): ...

@verilays.action.postgres(table="inventory", lookup_field="product_id", fields_to_compare={"stock": "new_stock"})
def set_stock(product_id, new_stock): ...
```

A relative update like `stock = stock - 2` can be checked only for values known in advance, not for the change itself ([#133](https://github.com/yinoni/verilays/issues/133)). Pass the new value instead, as `set_stock` does.

**4. Run your agent, then read the report:**

```
docker compose exec verilays-worker verilays report
```

### Using LangGraph?

A LangGraph node takes one argument, the graph's state, so use `verilays.langgraph` instead of `verilays.action`. It's the same decorator, but `fields_to_compare` names keys of the state instead of arguments:

```python
@verilays.langgraph.postgres(table="bookings", lookup_field={"id": "booking_id"},
                             fields_to_compare=["customer", "time"])
def create_booking(state):
    booking_id = db.insert(state["customer"], state["time"])
    return {"booking_id": booking_id}
```

The state can be a dict, a `TypedDict`, a dataclass or a Pydantic model. Only the checked keys are saved. For a node that writes outside a Postgres or MySQL table, use `@verilays.langgraph(system=..., verify=fn)`, which saves the whole state as the arguments.

### Using Langfuse?

When a tool runs inside a Langfuse trace, its action is linked to that trace and tool call. Install the extra in your agent:

```
pip install "verilays[langfuse]"
```

And give the worker your Langfuse keys in `.env`:

```
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=https://cloud.langfuse.com
```

Each verdict then shows up in Langfuse as a `verilays` score on the tool call, with a line saying what happened: `Missing: we didn't find the record in the system, even after checking past the deadline`.

On a `mismatch`, that line includes the real values from your database (`start_time: expected 10:00, got 11:00:00`), so they're sent to Langfuse too.

Once the verdict is final, it also shows up as a `verilays.check` span nested under the tool call (see below). The score can change, for example from `verified` to `ambiguous`; the span is sent once.

### Braintrust, Phoenix or any OpenTelemetry backend

The worker sends each final verdict as a `verilays.check` span, nested under the tool call's span, in the same trace. Install the extra where the worker runs:

```
pip install "verilays[otel]"
```

And give the worker one of these in `.env`:

```
# Any OTLP backend (Phoenix, Jaeger, an OTel Collector, ...): the standard OTel variables
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
OTEL_EXPORTER_OTLP_HEADERS=api_key=...

# Braintrust
BRAINTRUST_API_KEY=sk-...
BRAINTRUST_PARENT=project_name:my-agent
```

With only the Langfuse keys above, the span goes to Langfuse. If several are set, `OTEL_EXPORTER_OTLP_*` wins, then Braintrust, then Langfuse: the span goes to one place. To send it to several, point `OTEL_EXPORTER_OTLP_ENDPOINT` at an OTel Collector.

The span carries the verdict as GenAI evaluation attributes, on the span and on a `gen_ai.evaluation.result` event: `gen_ai.evaluation.score.label` is the status, `gen_ai.evaluation.score.value` is 1 for `verified` and `verified_late` and 0 otherwise, and `gen_ai.evaluation.explanation` is the same text Langfuse gets. Braintrust turns the event into a score.

It's sent once, when the status is final: `verified` after its deadline, `missing` and `mismatch` after the late window, the others as soon as they're set. Only actions that ran inside a trace are sent. If the backend is down, the worker logs a warning and sends it again on its next pass.

### Alerts to a webhook

Give the worker a URL in `.env`, and it POSTs each failure there as JSON:

```
VERILAYS_WEBHOOK_URL=https://your-app.example.com/verilays-alerts
```

It sends `missing`, `mismatch`, `ambiguous` and `expired`, once each, only when the status is final. A `missing` or `mismatch` is sent when its late window ends (twice the deadline), since a later check could still find the write and make it `verified_late`. So with a 1 hour deadline, a mismatch alert arrives up to 2 hours after the tool ran.

The body's `text` explains what happened in plain sentences, so a Slack incoming webhook shows it as the message. The other fields are for code: `action_id`, `tool_name`, `status`, `checker_version`, `evidence`, `error`, the saved `params` and `result`, and `run_id` and `span_id` (`null` when the tool ran outside a trace). If the webhook is down, the worker logs a warning and tries again on its next pass. An alert can arrive twice, so use `action_id` to skip one you've already seen.

#### If the checker itself stops

If the worker crashes, a deploy breaks it, or its scheduler is off, no verdicts arrive — and no verdicts look exactly like everything passing. So Verilays also alerts on expected work: an action still `pending` well past the point where checking should have finished (its late deadline, twice the deadline from when it ran) can only mean the checker is not finishing its work.

When the oldest such action crosses the threshold (`VERILAYS_STALL_THRESHOLD`, default `5m`), the webhook gets one `checker_stalled` event per stall, not one per action:

```json
{"event": "checker_stalled", "test": false, "text": "The Verilays checker looks stopped: …",
 "overdue_count": 3, "oldest_overdue_seconds": 412, "threshold_seconds": 300,
 "stall_started_at": "2026-12-09T12:00:00+00:00", "last_check_cycle_at": "2026-12-09T11:52:00+00:00",
 "likely_cause": "worker_not_cycling", "checker_version": "0.0.9"}
```

`likely_cause` splits the two ways checking stops. The worker writes a heartbeat every pass, even when nothing is pending: a stale heartbeat (`worker_not_cycling`) means the worker stopped, while a fresh heartbeat with a growing `oldest_overdue_seconds` (`checks_failing`) means the checks themselves keep failing, for example the checked database is down. The episode clears once no action is past its late deadline any more, so a backlog draining slowly doesn't flap. The MCP `summary` exposes the same signal as `still_checking.oldest_overdue` (with `overdue_count` and `checker_heartbeat_age`) while stalled, and nothing when healthy, so an assistant can say "the checker looks stopped" instead of reporting a clean window.

A stall check inside the worker dies with the worker, so run it outside the worker process — cron, a scheduler, the API process:

```
*/5 * * * * verilays stall-check   # exits 1 while stalled, 0 when healthy
```

The worker also evaluates the stall state each pass, so a recovered worker clears its own episode once the backlog drains; the separate `stall-check` is what notices when the worker never comes back. One step further: a separate process in the same deploy can still be silently off (a scheduler configured but never executing). Only an external expectation covers that — have `stall-check` ping an outside endpoint each run (a dead man's switch such as a heartbeat monitor), and alert when the ping goes missing.

#### Test your alerting

The stall alert is itself a check that can be missing or misconfigured, and then it reports nothing too. Before trusting it, break it on purpose once, in staging:

1. Stop the verdict worker.
2. Make one write through a decorated tool, so an action is recorded `pending`.
3. Wait for the late deadline plus the threshold (with the default 1 minute deadline and `5m` threshold: about 7 minutes), with `verilays stall-check` running on its schedule.
4. Confirm the `checker_stalled` event arrives at the webhook. If it doesn't, the alerting path — not the checker — is what needs fixing.
5. Start the worker again and confirm the episode clears once the action gets its verdict.

That break-it test proves detection. To prove only the delivery path, without stopping anything:

```
verilays stall-check --test
```

It sends a `checker_stalled` event with `"test": true` to `VERILAYS_WEBHOOK_URL` and records no episode.

### Ask from an agent (MCP)

`verilays mcp` is a read-only MCP server over the action store, so an agent can ask "what failed?". It runs with [`uv`](https://docs.astral.sh/uv/), which downloads `verilays` from PyPI the first time it starts:

```
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Add it to Claude Code:

```
claude mcp add verilays -e VERILAYS_DSN=postgresql://... -- uvx --from "verilays[mcp]" verilays mcp
```

Or to Claude Desktop: open Settings → Developer → Edit Config, add this to `claude_desktop_config.json`, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "verilays": {
      "command": "/Users/you/.local/bin/uvx",
      "args": ["--from", "verilays[mcp]", "verilays", "mcp"],
      "env": {
        "VERILAYS_DSN": "postgresql://user:password@host:5432/dbname"
      }
    }
  }
}
```

`command` is the full path that `which uvx` prints, because Claude Desktop doesn't use your shell's `PATH`. `VERILAYS_DSN` is the action store, the database you pass to `verilays.init`.

For any other MCP client, `pip install "verilays[mcp]"` and point it at the command `verilays mcp`, with `VERILAYS_DSN` set.

Its tool `list_actions` returns the same actions `verilays report` lists under "Needs attention", newest first, at most 50. It leaves out verdicts that can still change, such as a `mismatch` before its deadline or a `missing` inside its late window. Each action has a `reason` (the report's line), the `diff`, the saved `params`, and the `run_id` and `span_id` of the trace.

Its tool `summary` gives each tool's counts: what needs attention by status, how many verified, and what's still being checked. For a `mismatch`, `by_field` names the fields that differed, with `failing_since`, when each field started failing, so a new break stands out from an old one. `since` (e.g. `"1h"`) compares it with the window before.

`uvx` reuses the version it installed first. To update to the newest release, run `uvx --refresh --from "verilays[mcp]" verilays mcp` once.

The server runs on your machine over stdio, with no port, and opens the action store read-only. A read-only database user is still a good idea.

## How it works

1. The decorator runs your tool unchanged, then records the tool name, a deadline and what the worker needs to check: for `action.postgres`, only the lookup field and the compared fields. A custom `verify=` check also saves the tool's arguments and result.
2. The worker picks up pending actions and looks the record up in your database. It opens that connection read-only, so the database refuses any write from it even if the user in the URL could write. A read-only user is still a good idea.
3. It keeps checking until the deadline, and a `missing` or `mismatch` action keeps being checked through the late window after it (twice the deadline in all). Found with the right values is `verified` — or `verified_late` when it only shows up after the deadline — different values is `mismatch`, and still not there when the late window ends is `missing`.

If Verilays can't record a call, your tool still runs and returns as normal. It never breaks your agent.

Everything runs in your infrastructure: the action store is your Postgres, and the worker is your container (`Dockerfile`, configured with env vars only). Nothing is sent to us. If you turn on Langfuse, an OpenTelemetry backend or a webhook, verdicts go to your own project, backend or URL.

## Statuses

| status | meaning |
|---|---|
| `pending` | not found yet; checked again until the deadline |
| `verified` | the write is there, with the right values |
| `verified_late` | the write is there with the right values, but was first seen after the deadline, inside the late window (the report and the Langfuse score say how late) |
| `mismatch` | the write is there, with different values (the report shows the diff) |
| `missing` | still not found when the late window ends (twice the deadline) |
| `ambiguous` | verified, then changed or deleted before the deadline |
| `failed` | the tool raised; the agent got the same exception |
| `expired` | the check itself kept failing until the deadline, so we never found out |
| `check_error` | the worker is set up wrong (e.g. a missing `VERILAYS_POSTGRES`); retried when it restarts |

An action with the same `fields_to_compare` values as one inside `duplicate_window` (default `1m`) is listed as a duplicate of it.

Every verdict also records the version of Verilays that produced it (`checker_version` in the store, the webhook payload and the MCP action; "checked by verilays …" in the report and the Langfuse comment), so a verdict can be re-audited against the exact rules that made it.

## What it doesn't do (yet)

- **Postgres, MySQL and Google Calendar checks are built in.** For anything else, write the check yourself (below).
- **It only sees actions that go through a wrapped tool.** If the agent never calls the tool, there's nothing to check.
- **It checks that the record matches what the agent passed, not whether it was the right action.**
- **A row that already existed with the same values reads as `verified`.**
- **The tool has to return the lookup key** (`{"id": 42}`).

### Not Postgres or MySQL?

Write the check yourself and pass it as `verify=`. It gets the tool's arguments, its result and the action's row, and returns a `CheckResult`:

```python
from verilays.checks import CheckResult

def order_exists(params, result, row):
    order = shop_api.get_order(result["id"])
    if order is None:
        return CheckResult.not_found()
    if order["amount"] != params["amount"]:
        return CheckResult.mismatch(diff={"amount": {"expected": params["amount"], "got": order["amount"]}})
    return CheckResult.verified()

@verilays.action(system="shop-api", verify=order_exists, deadline="2m")
def create_order(customer, amount): ...
```

The worker has to import that function, so run it from your agent's project, in the same environment, and point it at your module:

```
verilays worker --app myagent.tools --every 10
```

It reads its settings from a `.env` in the folder it runs in (`VERILAYS_DSN`, plus whatever your check needs), or from another file with `--env-file path/to/.env`. A variable already set in the shell wins over the file.

## What's next

What we plan to build is in the [issues](../../issues): checks for more systems, more ways to catch a bad action, and more ways to see the results. Give a 👍 to the ones you want, and we build the most wanted first.

Something Verilays missed, or caught? A system it should check? [Open an issue](../../issues). We read every one.

Want to build one yourself? [CONTRIBUTING.md](CONTRIBUTING.md) shows how, and issues labelled `good first issue` are a good place to start.

## Demo

Needs only Docker. From a clean checkout (`git clone https://github.com/yinoni/verilays && cd verilays`):

```
docker compose run --build --rm demo
```

It starts Postgres and runs a booking agent through eight scenarios while the worker checks every 3 seconds. After the 40-second deadline it prints `verilays report`. About a minute in all.

The `connection refused` warning in the output is on purpose: it's the "store down" scenario, where the tool still runs.

| scenario | what the tool does | outcome |
|---|---|---|
| happy path | writes the row | `verified` |
| silent no-op | returns `{"id": 999}`, writes nothing | `missing` at the deadline |
| wrong values | saves 11:00 instead of 10:00 | `mismatch`, with the diff |
| late write | returns the id now, writes the row 15s later | `verified` on a later check |
| duplicate | the same booking twice | the second is listed as a duplicate |
| overwritten | writes the row; someone moves it to 12:00 after it was verified | `ambiguous` |
| tool raises | raises `RuntimeError` | `failed`; the agent gets the same exception |
| store down | works, but the action store can't be reached | not recorded; a warning is logged |

## License

[Apache-2.0](LICENSE)
