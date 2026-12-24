# Check what the agent did in the last 7 days

`verilays lookback` reads the agent's past tool calls, finds the record each one should have written, and marks it `verified`, `mismatch`, `missing`, `changed later`, `cancelled later`, `duplicate` or `ambiguous`. It only reads. It never calls the agent's tools and needs no change to the agent's code.

## 1. Say what will happen

Before anything runs, show this line, word for word:

> Verilays checks your agent's last 7 days on this computer, read-only. The full report stays here. Nothing is sent to Verilays.

## 2. Find what the agent said it did

The actions must come from a log of what the agent **said**: the tool it called, when, with which arguments, and what the tool answered. Look for them in this order:

- **A voice or tracing platform.** Check which of these variable names are set, in the environment or in `.env`, without printing their values: `RETELL_API_KEY`, `VAPI_API_KEY`, `LANGFUSE_PUBLIC_KEY` with `LANGFUSE_SECRET_KEY`. Found one: use `--from retell`, `--from vapi` or `--from langfuse`. It pulls the last 7 days. A self-hosted or regional platform address goes in `RETELL_BASE_URL`, `VAPI_BASE_URL` or `LANGFUSE_BASE_URL` (`LANGFUSE_HOST` also works for the pull; the worker reads only `LANGFUSE_BASE_URL`).
- **An exported file** in the folder: a Retell, Vapi or Langfuse JSON export, or a CSV or Excel sheet with one row per tool call. Use `--actions <file>`.
- **The agent's own log.** Read the agent's code to find where it records its tool calls: a messages or tool-call table, or log files. Write the last 7 days of it as an actions CSV, `verilays-actions.csv`, one row per tool call:

  ```
  call_id,time,agent,tool,result,start_time,email
  c-101,2026-12-09T14:02:00Z,receptionist,create_booking,"{""booking_id"": 42}",2026-12-10T15:00:00Z,dana@example.com
  ```

  `call_id`, `time`, `agent` and `tool` are required, `result` is the tool's answer as a JSON object, and every other column is one of the tool's arguments. Read the table with a read-only query; never write to it. Then use `--actions verilays-actions.csv`.

## 3. Never check a record against itself

The records the tools wrote (the bookings table, the calendar) are what gets checked. They are never the actions. Checking a booking row against that same booking row always says `verified`, and proves nothing.

If the only trace of what the agent did is the record it wrote, stop. Say this, word for word, and run nothing:

> I can't find what your agent said, only what's in the database, so there's nothing to compare.

For example: a booking agent whose `book_visit` tool inserts into `bookings`, and which logs nothing else. There is no messages table, no tool-call table, no log file and no platform key. Every `bookings` row is the record itself, so the skill gives the message above and no report.

## 4. Show the match and wait for one yes

For each tool that changes something, find where it writes, and how a call finds its record:

- **The records as a file** (a CSV, Excel or JSON export, or a Google Calendar `.ics`): run the command from step 5 with `--records <file>` and without `--setup`. It prints the tools found and a draft setup.
- **The records read live:** read the agent's code for the table and the id, and write the setup yourself. The connection comes from `VERILAYS_POSTGRES` or `VERILAYS_MYSQL`, or from the agent's own variable with `url_env:`. If the variable isn't set, ask the person to put it in `.env`; never ask for the URL in chat.

  ```yaml
  tools:
    create_booking:
      system: postgres
      table: bookings
      url_env: DATABASE_URL
      lookup_field: {id: booking_id}
      fields_to_compare: [start_time, email]
      last_changed: updated_at
  ```

Tell the person the match in plain words, one line per tool. For example: "`create_booking`: the `booking_id` it answered is the row's `id` in `bookings`; compare `start_time` and `email`. `check_availability` only reads, so it isn't checked." Wait for their yes, fix anything they correct, then save it as `verilays-setup.yaml`.

## 5. Run it and show the summary

```
uvx verilays lookback --actions verilays-actions.csv --setup verilays-setup.yaml
```

Use `--from …` in place of `--actions`, and add `--records <file>` if the records are a file. Without `uv`, use `pipx run verilays lookback …`.

It prints counts and one line per catch, with no values:

```
9 tool calls in 8 calls checked: 4 verified, 1 mismatch, 1 missing, 1 duplicate, 2 ambiguous.
create_booking · 7 Dec 16:20 · mismatch · start differed
create_booking · 8 Dec 09:05 · missing · not found
create_booking · 8 Dec 11:45 · duplicate · same record as an earlier call
Full report, with values: /…/verilays-report-2026-12-14.html
```

Show the person that output, and tell them to open the report file in a browser. **Never read the report file into the chat.** It holds names, emails and times.

A line starting `warning: <tool> not checked` names a tool with a bad setting. The rest were still checked. Fix that tool's setup and run again.

To check every action from now on, not only the last 7 days, offer to set up the decorator and worker: that is the setup job in `SKILL.md`.
