---
description: A tool that inserts, updates or deletes a document in MongoDB (including Atlas).
---

# A tool that writes to MongoDB

Use `@verilays.action.mongodb(...)`. The worker finds the document and compares it with what the agent passed. No check code is needed.

```python
@verilays.action.mongodb(collection="orders", lookup_field={"_id": "order_id"},
                         fields_to_compare=["customer", "amount"], deadline="2m")
def create_order(customer, amount):
    ...
    return {"order_id": str(new_id)}
```

## Filling in each setting

- **`instance`:** leave it out when the agent writes to one database; the worker reads its URL from `VERILAYS_MONGODB`. Only when it writes to several, give each a short name: `instance="crm"` → `VERILAYS_MONGODB_CRM`. The URL names the database: `mongodb://readonly:password@host:27017/shop` (an Atlas `mongodb+srv://...` URL works too, and must name the database the same way).
- **`env_var`:** instead of `instance`, when the agent already reads its database URL from a variable: `env_var="MONGODB_URI"`. It's the variable's **name**, not its value: never `env_var=os.environ["MONGODB_URI"]`. The worker then reads that variable, so there's no `VERILAYS_MONGODB` to set. Only the name is saved, never the URL. Don't pass both.
- **`db` and `url_env`** are the old names of `instance` and `env_var`, and still work.
- **`collection`:** the collection name in the database the URL names.
- **`lookup_field`:** the field that identifies the document, usually `_id`. The tool must either return it in a dict (`{"order_id": str(new_id)}`) or take it as an argument (`cancel_order(order_id)`). When the name differs from the field, map it, field first: `lookup_field={"_id": "order_id"}`. A hex string matches an `ObjectId` `_id`. If the tool does neither, don't change it; leave it unchecked and tell the person.
- **`fields_to_compare`:** tool arguments that are saved as-is into fields. A list when argument and field share a name (`["customer"]`), a dict `{field: argument}` when they don't (`{"customer_name": "customer"}`). A dotted field (`"address.city"`) reads into a subdocument. Leave out any argument the tool transforms before saving. Every argument named here must be in the tool's signature, or the tool is left unchecked with a warning.
- **`optional_fields`:** compared fields whose difference alone still verifies, recorded in the evidence as `optional_differences`: `optional_fields=["notes"]`. Names are record fields, as `fields_to_compare` names them, and must be in `fields_to_compare` — a typo leaves the tool unchecked with a warning. Leave fields that change on their own (`updated_at`, counters) out of `fields_to_compare` entirely.
- **`expected`:** values the tool sets that aren't its arguments, such as `{"status": "cancelled"}` for a cancel tool.
- **`exists=False`:** for a delete tool. The action is verified once the document is gone.
- **`deadline`:** how long the write may take to appear: `"10s"`, `"5m"` or `"1h"` (default `"1m"`). Set it longer for tools that write through a queue or a slow API.
- **`duplicate_window`:** two calls with the same compared values inside this window flag the second as a duplicate (default `"1m"`).

## Gotchas

- A wrong setting doesn't break the tool. It leaves the tool unchecked and logs `<tool> runs but is not checked: <why>`. Look for that warning in the agent's logs after wiring.
- Only the lookup field and the compared fields are stored, and only the compared fields are read back, so the rest of the document never reaches the action store.
- Give the worker a read-only database user if you can (MongoDB's built-in `read` role). The worker only reads, but unlike Postgres it can't open the connection read-only, so the user's role is what refuses a write.
- The action store stays in Postgres; only the checked documents live in MongoDB.
