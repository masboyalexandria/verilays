# Hand-labelled traces for the judge (#54)

`traces.json` holds 26 short agent conversations, in the shape Langfuse returns them: one model call
(`GENERATION`) that ends in a tool call, and the tool call itself (`TOOL`). They are made up, written
and labelled by hand, to try the judge from #54 before building it: how many real cases it catches,
and how many false alarms it raises.

Each tool call's `metadata` has two labels:

| Field | What it says |
|---|---|
| `expected`, `wrong_fields` | The hard check: the record matches what the agent passed, so always `verified`, `[]` |
| `judge_expected`, `judge_wrong_fields` | What the judge should say: `match`, or `suspect` with the fields that don't match what the user asked for |
| `note` | Why, in one line |

14 traces are `suspect` and 12 are `match`. The `match` ones are there to count false alarms, so most
of them look wrong at first sight and aren't:

- the user changed their mind and the agent used the new value
- the time is in UTC and the user's is local (10:00 in New York is 15:00Z)
- relative dates ("tomorrow", "the 5th") and spoken values ("eden at example dot com")
- the user accepted a different slot the agent offered
- a request with no field in the tool (a high chair)

Some traces can only be judged with the agent's turns, not just the user's: the user says "Yes
please" to a slot the agent offered, or "The Thursday one" from a list the agent read out (traces
12 and 18 to 21). If the judge is sent only the user's messages, expect it to get these
wrong.

All dates are in November 2026. Today, in every system prompt, is Monday 2 November.
