---
description: A tool that books a hotel room in Mews (a reservation).
---

# A tool that books a room in Mews

Use `@verilays.action.mews(...)`. The worker reads the reservation back from Mews and compares it with what the agent passed. No check code is needed.

```python
@verilays.action.mews(lookup_field="reservation_id",
                      fields_to_compare=["arrival", "departure", "room_category_id", "rate_id", "guests"],
                      deadline="2m")
def book_room(arrival, departure, room_category_id, rate_id, guests):
    ...
    return {"reservation_id": reservation["Id"]}
```

## Filling in each setting

- **`instance`:** leave it out when the agent books one hotel; the worker reads its access token from `VERILAYS_MEWS`. Only when it books several, give each a short name: `instance="split"` → `VERILAYS_MEWS_SPLIT`. Every hotel shares the integration's client token, `VERILAYS_MEWS_CLIENT_TOKEN`.
- **`env_var`:** the NAME of a variable that already holds the hotel's access token, such as `env_var="MEWS_ACCESS_TOKEN"`. Only the name is saved, never the token.
- **`hotel`** is the old name of `instance`, and still works.
- **`lookup_field`:** the name the tool returns (or takes) the reservation's id under, usually `"reservation_id"`: Mews's `Id`, a GUID, not the confirmation number. The tool must return it in a dict (`{"reservation_id": "..."}`) or take it as an argument. If the tool does neither, don't change it; leave it unchecked and tell the person.
- **`fields_to_compare`:** the reservation fields to compare with the tool's arguments: `arrival`, `departure`, `room_category_id`, `rate_id`, `guest_id`, `guests`, `state`. A list when argument and field share a name (`["arrival"]`), a dict `{field: argument}` when they don't (`{"room_category_id": "room_type_id"}`). `arrival` and `departure` are dates at the hotel (`"2027-02-12"`, a `date`, or a datetime with a time zone). `guests` is the total number of people. Every argument named here must be in the tool's signature, or the tool is left unchecked with a warning.
- **`optional_fields`:** compared fields whose difference alone still verifies, recorded as `optional_differences`: `optional_fields=["guests"]`. Names must be in `fields_to_compare`; `state` can't be optional, since it's always checked.
- **`expected_state`:** the state a finished booking has: `"Confirmed"` (default), or `"Optional"` for a tool that only holds a room. The state is always checked, so a canceled reservation never verifies.
- **`deadline`:** how long the booking may take to show up and settle: `"10s"`, `"5m"` or `"1h"` (default `"1m"`).
- **`duplicate_window`:** a second call with the same compared values inside this time (default `"1m"`) is listed as a duplicate of the first.

## Gotchas

- A Mews access token can't be limited to reading. Ask the person for a dedicated integration with read permissions only, not the token the agent books with.
- The worker needs `VERILAYS_MEWS_URL=https://api.mews-demo.com` against Mews's demo; without it, it reads `https://api.mews.com`.
- A wrong setting doesn't break the tool. It leaves the tool unchecked and logs `<tool> runs but is not checked: <why>`. Look for that warning in the agent's logs after wiring.
- Only the reservation id and the compared arguments are stored, so guest names, emails and card numbers never reach the action store.
- A reservation canceled after the deadline isn't seen: a verified action is only read again until its deadline.
