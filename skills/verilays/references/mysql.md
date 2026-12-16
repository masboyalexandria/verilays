---
description: A tool that inserts, updates or deletes a row in MySQL (including MariaDB, RDS and PlanetScale).
---

# A tool that writes to MySQL

Use `@verilays.action.mysql(...)`. The worker finds the row and compares it with what the agent passed. No check code is needed.

```python
@verilays.action.mysql(table="bookings", lookup_field="id",
                       fields_to_compare=["room", "start_time"], deadline="2m")
def create_booking(room, start_time):
    ...
    return {"id": new_id}
```

## Filling in each setting

- **`instance`:** leave it out when the agent writes to one database; the worker reads its URL from `VERILAYS_MYSQL`. Only when it writes to several, give each a short name: `instance="crm"` → `VERILAYS_MYSQL_CRM`. The URL names the database: `mysql://readonly:password@host:3306/shop`.
- **`env_var`:** instead of `instance`, when the agent already reads its database URL from a variable: `env_var="DATABASE_URL"`. It's the variable's **name**, not its value: never `env_var=os.environ["DATABASE_URL"]`. The worker then reads that variable, so there's no `VERILAYS_MYSQL` to set. Only the name is saved, never the URL. Don't pass both.
- **`db` and `url_env`** are the old names of `instance` and `env_var`, and still work.
- **`table`:** the table name in the database the URL names.
- **`lookup_field`:** the column that identifies the row, usually `id`. The tool must either return it in a dict (`{"id": 42}`) or take it as an argument (`cancel_booking(id)`). When the name differs from the column, map it, column first: `lookup_field={"id": "booking_id"}`. If the tool does neither, don't change it; leave it unchecked and tell the person.
- **`fields_to_compare`:** tool arguments that are saved as-is into columns. A list when argument and column share a name (`["room"]`), a dict `{column: argument}` when they don't (`{"room_id": "room"}`). Leave out any argument the tool transforms before saving. Every argument named here must be in the tool's signature, or the tool is left unchecked with a warning.
- **`optional_fields`:** compared fields whose difference alone still verifies, recorded in the evidence as `optional_differences`: `optional_fields=["notes"]`. Names are record fields, as `fields_to_compare` names them, and must be in `fields_to_compare` — a typo leaves the tool unchecked with a warning. Leave fields that change on their own (`updated_at`, counters) out of `fields_to_compare` entirely.
- **`expected`:** values the tool sets that aren't its arguments, such as `{"status": "cancelled"}` for a cancel tool.
- **`exists=False`:** for a delete tool. The action is verified once the row is gone.
- **`deadline`:** how long the write may take to appear: `"10s"`, `"5m"` or `"1h"` (default `"1m"`). Set it longer for tools that write through a queue or a slow API.
- **`duplicate_window`:** two calls with the same compared values inside this window flag the second as a duplicate (default `"1m"`).

## Gotchas

- A wrong setting doesn't break the tool. It leaves the tool unchecked and logs `<tool> runs but is not checked: <why>`. Look for that warning in the agent's logs after wiring.
- Only the lookup field and the compared fields are stored, so other arguments, like a card number, never reach the action store.
- Give the worker a read-only database user if you can. The worker also opens the connection read-only.
- The action store stays in Postgres; only the checked rows live in MySQL.
