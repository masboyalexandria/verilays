# Try look-back by hand

A made-up dental clinic, Sunrise Dental, has a Retell voice agent that books visits into Google
Calendar. This folder holds one week of its calls and the calendar as it looks today. Some bookings went
wrong on purpose, and you can check that `verilays lookback` finds exactly those.

| File | What it is |
|---|---|
| `calls.json` | The agent's calls, as Retell exports them: 8 phone calls, 12 tool calls |
| `calendar.ics` | The clinic's calendar, as Google Calendar exports it (Settings → Import & export) |
| `setup.yaml` | How each tool is checked against the calendar |

Verilays only reads these files. It never calls the agent's tools or changes the calendar.

## What happened that week

| Tool call | Patient | What really happened | The report should say |
|---|---|---|---|
| tc_01b | Dana | booked; Dana called back later and moved it (tc_07a) | changed later, not the agent's fault |
| tc_02c | Omer | booked correctly | verified |
| tc_03a | Lior | the agent told her 9:00, the calendar has 10:00 | **mismatch** |
| tc_04a | Maya | the tool said "booked", but no event exists | **missing** |
| tc_05a | Noa | booked; the clinic cancelled it the next day | cancelled later, not the agent's fault |
| tc_06a, tc_06b | Ariel | the tool was slow, so the agent called it twice for one visit | **duplicate** |
| tc_07a | Dana | moved her visit to Thursday | verified (not a duplicate of her booking) |
| tc_08a | Eden | booked correctly | verified |
| 3 × check_availability | | only reads free slots | listed once as "not checked" |

The calendar also has a visit a person booked by phone (Ron). The agent never touched it, so the report
doesn't mention it.

## 1. Let Verilays guess the setup

Run from the repository's root folder. Without `--setup`, Verilays lists the tools it found and drafts a
setup from the two files.

```bash
uv run verilays lookback --actions examples/lookback/calls.json --records examples/lookback/calendar.ics
```

The draft should look up `create_booking` by `id: event_id`, and compare `start` with `start_time` and
`attendee_emails` with `email`. That's what `setup.yaml` says, written by hand.

## 2. Run the check

```bash
uv run verilays lookback --actions examples/lookback/calls.json --records examples/lookback/calendar.ics --setup examples/lookback/setup.yaml
```

It prints counts and one line per catch, with no names, emails or times from the files, so it's safe for an
AI assistant to read:

```
9 tool calls in 8 calls checked: 4 verified, 1 mismatch, 1 missing, 1 duplicate, 2 ambiguous.
create_booking · 7 Dec 16:20 · mismatch · start differed
create_booking · 8 Dec 09:05 · missing · not found
create_booking · 8 Dec 11:45 · duplicate · same record as an earlier call
Full report, with values: /…/verilays-report-2026-12-14.html
```

The full report is that file, in the folder you ran the command from. Open it in a browser. It says this
(only the "checked at" time differs):

```
9 tool calls in 8 calls from 2026-12-07T14:02:00Z to 2026-12-08T14:15:00Z, checked at 2026-12-04 11:14 UTC.

Results per agent
agent                    verified  mismatch  missing  duplicate  ambiguous  unchecked
agent_sunrise_reception         4         1        1          1          2          0

Needs attention
tc_03a  mismatch  start: expected 2026-12-09T14:00:00Z, got 2026-12-09T15:00:00Z
tc_04a  missing  not found
tc_06b  duplicate  same record as tc_06a (id=8q3w7e1r5t)

Changed by someone else after the call (not counted against the agent)
tc_01b  changed later  start: expected 2026-12-08T15:00:00Z, got 2026-12-10T15:00:00Z  (last changed 2026-12-08T13:00:05Z)
tc_05a  cancelled later  (last changed 2026-12-09T08:00:00Z)

Verified examples
tc_02c  id=3m8x1c5p2r  start=2026-12-08T11:00:00-05:00  attendee_emails=frontdesk@sunrise-dental.example, omer@example.com
tc_06a  id=8q3w7e1r5t  start=2026-12-11T11:00:00-05:00  attendee_emails=frontdesk@sunrise-dental.example, ariel@example.com
tc_07a  id=9k2f7d1a0q  start=2026-12-10T10:00:00-05:00

3 of 7 checked tool calls need attention (43%).

Not checked (no setup for these tools): check_availability ×3

Verilays only read these files. It never called the agent's tools.
```

Things worth checking by eye:

- The agent sends times in UTC, and the calendar keeps them in New York time. Omer's `16:00Z` and the
  calendar's `11:00-05:00` are the same moment, so he is verified.
- Every event has two guests, the clinic and the patient. A patient's email matches when it's one of them.
- Lior's event was last changed 10 seconds after her call started. That's the agent's own write, so it's a
  mismatch, not "changed later".

## 3. Break something yourself

Change the calendar and run step 2 again. Some ideas:

| Change in `calendar.ics` | Expected result |
|---|---|
| Omer's `DTSTART;TZID=America/New_York:20261208T110000` → `...T120000` | tc_02c becomes a mismatch |
| Delete Eden's whole event (from `BEGIN:VEVENT` to `END:VEVENT`) | tc_08a becomes missing |
| Change Eden's guest `eden@example.com` → `eden@other.com` | tc_08a: mismatch on `attendee_emails` |
| Change Omer's `STATUS:CONFIRMED` → `STATUS:CANCELLED` and his `LAST-MODIFIED` to `20261210T000000Z` | tc_02c: cancelled later |

Undo your changes afterwards:

```bash
git checkout examples/lookback/calendar.ics
```

## 4. Pull straight from Retell, Vapi or Langfuse

On your own agent, you can skip the export. `--from retell` (or `vapi`, `langfuse`) takes the place of `--actions`:
it lists your calls from the last 7 days with your own key and fetches each one.

```bash
export RETELL_API_KEY=...        # or VAPI_API_KEY, or LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY (+ LANGFUSE_BASE_URL)
uv run verilays lookback --from retell --records calendar.ics --setup setup.yaml
```

The keys are only read from these variables, and never printed.

Each platform's address can be changed, for a self-hosted or regional instance:

| Variable | Default |
|---|---|
| `RETELL_BASE_URL` | `https://api.retellai.com` |
| `VAPI_BASE_URL` | `https://api.vapi.ai` |
| `LANGFUSE_BASE_URL` | `https://cloud.langfuse.com` |

For Langfuse, `LANGFUSE_HOST` is accepted as an older name for the same thing in the
lookback pull (`LANGFUSE_BASE_URL` wins when both are set). The worker's verdict
scores and spans read only `LANGFUSE_BASE_URL`, so set that one if you run both.

The report is the one from step 2, with a first line that says what was pulled:
`Pulled from Retell, 2026-12-07T10:00:00Z to 2026-12-14T10:00:00Z: checked all 8 calls.`

- `--since 2d` or `--since 2026-12-12` starts later, and `--until` ends earlier. The window never goes
  further back than 7 days.
- A call the platform can't send is listed under "Couldn't check", and the rest are still checked.
- A refused key stops the run with the name of the variable to fix.
