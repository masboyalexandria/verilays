---
name: verilays
description: >-
  Set up Verilays on an AI agent, so every action the agent reports as done is checked against the system it wrote to. Use when the person wants to know whether their agent's tool calls really happened, says the agent claimed something that didn't land (a booking, an order, a refund, a cancellation), or asks to add Verilays, verify or check their agent's actions, or catch silent failures. Also use when the person wants to check what their agent already did, such as "check what my agent did in the last 7 days" or "did last week's bookings really happen".
---

# Verilays

Verilays checks whether an agent's actions really happened:

- **A decorator on each tool** records what the tool claimed.
- **A worker** reads the record back from the system the tool wrote to, and marks the action `verified`, `mismatch` or `missing`.

Your job is to wire it into the person's agent and prove that one action comes back `verified`.

**To check what the agent already did** ("check what my agent did in the last 7 days"), there is nothing to wire in: read [references/lookback.md](references/lookback.md) and follow it instead of the workflow below. The principles below still hold.

## Principles

1. **Read the README first.** Fetch https://github.com/yinoni/verilays#readme for the current install line and API. Don't write it from memory.
2. **Ask before you change their code.** Show the person the list of tools you plan to wrap and the check for each, and wait for their yes.
3. **Never trigger a real action to test it.** Call a tool only in a development or test environment, with test data, and only after the person says which one.
4. **Never ask for credentials in chat.** Database URLs go in environment variables or a `.env` file the person fills in.
5. **Only add the decorator. Never change a tool's code to fit Verilays.** Not its body, its arguments, its return value or its name, and don't split it into smaller functions. The only lines you add are the import, `verilays.init(...)`, and one decorator line per checked function. If a tool can't be checked as it's written, leave it unchecked and tell the person why.

## Workflow

### 1. Find the tools that change something

Read the agent's code and list its tools: functions with `@tool`, entries in a tools list, MCP tool handlers. For each one, note:

- whether it **changes something** (creates, updates, cancels or deletes a record, books, sends). Read-only tools, like search or lookup, need no check, so skip them.
- **where it writes:** which database and table, or which API.
- **what identifies the record:** the id it returns, or the id it was given.
- **whether it writes more than once,** such as an order row and an inventory update. Then the checks go on each function that does a write, not on the tool (see step 4).

The SDK is Python. If the tools are written in another language, tell the person, and point them to https://github.com/yinoni/verilays/issues to ask for their language.

### 2. Choose a check for each tool

- **It writes to Postgres** (including Supabase, Neon and RDS): read [references/postgres.md](references/postgres.md).
- **It writes to MySQL** (including MariaDB, RDS and PlanetScale): read [references/mysql.md](references/mysql.md).
- **It writes to MongoDB** (including Atlas): read [references/mongodb.md](references/mongodb.md).
- **It charges through Stripe** (a PaymentIntent): read [references/stripe.md](references/stripe.md).
- **It books a hotel room in Mews** (a reservation): read [references/mews.md](references/mews.md).
- **It writes anywhere else** (a calendar, a booking or CRM API, another database): read [references/other-systems.md](references/other-systems.md).

Show the person the plan before editing: each tool, where it writes, and the check you'll add.

### 3. Install and initialise

- Install Verilays as the README says, into the agent's environment and its dependency file.
- **The action store** is Verilays' own table, `verilays_actions`, in a Postgres they run. It can be the same Postgres as the app, or the `postgres` service from the repo's `docker-compose.yml`. Ask which.
- Call `verilays.init(os.environ["VERILAYS_DSN"])` once at the agent's startup, before any tool runs.

### 4. Wrap the tools

- Put the Verilays decorator directly on the function, under any framework decorator such as `@tool`.
- **Except a decorator that opens a transaction** (DBOS `@transaction`, Django `@atomic`): put Verilays above it, so the write is committed before `check_now` looks for it.

  ```python
  @verilays.action.postgres(table="purchases", lookup_field="order_id", fields_to_compare={"order_status": "status"})
  @DBOS.transaction()
  def update_purchase_status(order_id, status): ...
  ```
- **A tool that writes more than once:** put a decorator on each function it already calls that writes, not on the tool. Each write gets its own check, so a stale inventory row shows up even when the order row is fine. If the writes are inline in the tool's body, don't move them into functions: check the one write the tool's arguments and result can find, and tell the person the others aren't checked.
- **A relative update** (`stock = stock - 2`) can be checked only for values known in advance, not for the change itself. Tell the person; don't rewrite it.
- **A tool that neither returns nor takes the record's id** can't be looked up. Leave it unchecked and tell the person; don't change what it returns.
- **A field that may differ** (a `description` the API reformats, `notes` another service appends to): add it to `fields_to_compare` and name it in `optional_fields=[...]`. A difference there alone still verifies, recorded as `optional_differences`; every other compared field stays required. Names are record fields and must be in `fields_to_compare`. Leave self-changing fields (`updated_at`, counters) out of `fields_to_compare` entirely rather than marking them optional.
- A LangGraph node takes the graph's state: use `verilays.langgraph.postgres(...)`, `verilays.langgraph.mysql(...)`, `verilays.langgraph.mongodb(...)`, `verilays.langgraph.stripe(...)`, `verilays.langgraph.mews(...)` or `verilays.langgraph(...)` in place of `verilays.action...`, with `fields_to_compare` naming keys of the state.
- When you're done, the diff of every tool file is decorator lines only (plus the import).

### 4b. Optional: tell the agent right away

The worker's verdict comes later. To let the agent hear "this looks wrong" in the same run, and correct itself, ask the person if they want it. Then:

- Add `check_now=True` to the tool's decorator. The tool's check also runs right after it returns. Its return value doesn't change.
- **LangChain `create_agent`:** add `middleware=[verilays.langgraph.Summary()]`, and install `verilays[langgraph]`. That's all: before each model call, it adds a note such as `book (id 42): looks wrong, not final: room expected 4, differs`.
- **A hand-built LangGraph graph, or the person's own agent loop:** call `verilays.start_run()` right before each `graph.invoke(...)` or before the loop, in the code that handles the request. Not once at startup, and not inside the graph: a list created there doesn't reach the tools. Then add the note before each model call: `verilays.langgraph.summary_node` as a node between the tools and the model, or `note = verilays.summary()` in the loop.
- The check runs in the agent's process, so it needs the database URL there too. A tool with `env_var=` (such as `env_var="DATABASE_URL"`) already has it: the check reads the variable the agent connects with, and nothing needs adding. Otherwise, set `VERILAYS_POSTGRES`, `VERILAYS_MYSQL` or `VERILAYS_MONGODB` (or `_<INSTANCE>` for `instance=`) in the agent's environment too.

### 5. Run the worker

**Ask the person where the worker runs,** before setting it up:

- **Inside the agent, as a thread:** nothing more to deploy. Checks run only while the agent runs, so pick this for an agent that stays up, such as a web server, not for a short script or a serverless function.
- **As a separate process or container:** one more thing to deploy, but it checks even while the agent is down or restarting.

Both need these **environment variables**, where the worker runs:

- `VERILAYS_DSN`: the action store.
- `VERILAYS_POSTGRES`: the database the Postgres checks read (`VERILAYS_POSTGRES_<INSTANCE>` for each tool with `instance=`; the agent's own variable, such as `DATABASE_URL`, for each tool with `env_var=`).
- `VERILAYS_MYSQL`: the database the MySQL checks read (`VERILAYS_MYSQL_<INSTANCE>` for each tool with `instance=`; the agent's own variable for each tool with `env_var=`).
- `VERILAYS_MONGODB`: the database the MongoDB checks read (`VERILAYS_MONGODB_<INSTANCE>` for each tool with `instance=`; the agent's own variable for each tool with `env_var=`).
- The old names `db=` and `url_env=` still work, the same as `instance=` and `env_var=`.
- Optional, to see each verdict in the agent's traces: the Langfuse keys, `OTEL_EXPORTER_OTLP_*`, or `BRAINTRUST_API_KEY` with `BRAINTRUST_PARENT`. The worker then sends each final verdict as a span under the tool call. Outside the Langfuse setup, install `verilays[otel]` where the worker runs. The README, "Braintrust, Phoenix or any OpenTelemetry backend", has the details.

**Inside the agent:** change the `init` call from step 3 to `verilays.init(os.environ["VERILAYS_DSN"], worker_every=10)`. That's all: it checks every 10 seconds in a background thread, which stops when the agent exits. Its verdicts show in the agent's log, or on stderr if the agent set up no logging. The worker reads the variables from the agent's process environment (`os.environ`), not from `--env-file`: if the agent reads `.env` into a settings object only (pydantic-settings, for example), also load it into the environment, such as with `python-dotenv` or `env_file:` in Docker Compose, or the checks end up `check_error`. Any script or test that imports the agent also starts a worker; that's harmless, since two workers never check the same action.

**As a separate process:**

- **The command:** `verilays worker --every 10`. It reads the variables from the environment, or from a `.env` in the folder it runs in (`--env-file <path>` for another file).
- **Only built-in checks (`action.postgres`, `action.mysql`, `action.mongodb`):** it can run as the generic container, `deploy/docker-compose.yml` in the repo, configured with environment variables only.
- **Any custom `verify=`:** the worker has to import the person's code and its packages, so run it from the agent's project, in the agent's environment, with `--app <module>`.

### 6. Prove it works

1. In a development environment, call one wrapped tool once, with test data the person approves.
2. Run `verilays worker --once`, then `verilays report`. This works for either choice in step 5.
3. The action should be `verified`.
   - **`check_error`:** the report says why, usually a missing environment variable.
   - **Stays `pending`:** the reason is in that action's `error` column in `verilays_actions`. It's usually a wrong table or column name, or a `lookup_field` that doesn't match what the tool returns.
   
   Fix the decorator's settings, not the tool, and run again.

Don't call the setup done until one action shows `verified`.

### 7. Hand over

Tell the person:

- which tools are checked, and how, including tools whose writes are checked one by one;
- any relative update that is checked only for its result, not its change;
- any tool or write left unchecked because checking it would mean changing its code;
- where the worker runs (inside the agent or separately), and how to run it in production;
- that `verilays report` shows every action that needs attention, and why.

If a tool needed a custom check for a system others use too, mention that it could become a built-in check for everyone: `CONTRIBUTING.md` in the repo explains how, or they can open an issue. Only mention it once.
