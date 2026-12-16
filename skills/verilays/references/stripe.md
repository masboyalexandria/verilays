---
description: A tool that charges a customer through Stripe (a PaymentIntent).
---

# A tool that charges through Stripe

Use `@verilays.action.stripe(...)`. The worker reads the PaymentIntent back from Stripe and compares it with what the agent passed. No check code is needed.

```python
@verilays.action.stripe(lookup_field="payment_intent_id",
                        fields_to_compare=["amount", "currency", "customer"], deadline="2m")
def charge_customer(amount, currency, customer):
    ...
    return {"payment_intent_id": intent.id}
```

## Filling in each setting

- **`instance`:** leave it out when the agent charges one Stripe account; the worker reads its key from `VERILAYS_STRIPE`. Only when it charges several, give each a short name: `instance="eu"` → `VERILAYS_STRIPE_EU`. The key is a restricted key scoped to PaymentIntents: Read, so the worker can read payments back but never move money.
- **`env_var`:** instead of `instance`, when the restricted key is already in a variable: `env_var="STRIPE_RESTRICTED_KEY"`. It's the variable's **name**, not its value: never `env_var=os.environ["STRIPE_RESTRICTED_KEY"]`. The worker then reads that variable, so there's no `VERILAYS_STRIPE` to set. Only the name is saved, never the key. Don't pass both.
- **`account`** is the old name of `instance`, and still works.
- **`lookup_field`:** the name the tool returns (or takes) the PaymentIntent's id under, usually `"payment_intent_id"`. The tool must return it in a dict (`{"payment_intent_id": "pi_..."}`) or take it as an argument. If the tool does neither, don't change it; leave it unchecked and tell the person.
- **`fields_to_compare`:** the PaymentIntent fields to compare with the tool's arguments: `amount`, `amount_received`, `currency`, `customer`, `status`, `description`, `receipt_email`. A list when argument and field share a name (`["amount"]`), a dict `{field: argument}` when they don't (`{"amount": "amount_cents"}`). Amounts are in minor units (cents), as Stripe stores them. Every argument named here must be in the tool's signature, or the tool is left unchecked with a warning.
- **`optional_fields`:** compared fields whose difference alone still verifies, recorded as `optional_differences`: `optional_fields=["description"]`. Names must be in `fields_to_compare`; `status` can't be optional, since it's always checked.
- **`expected_status`:** the status a finished charge has: `"succeeded"` (default), or `"requires_capture"` for a tool that only authorizes. The status is always checked, so a payment still processing never verifies; it is rechecked until the deadline, then reported as a mismatch naming its status.
- **`deadline`:** how long the payment may take to settle: `"10s"`, `"5m"` or `"1h"` (default `"1m"`). Give slower payment methods (bank debits, vouchers) a longer one.

## Gotchas

- Never set `VERILAYS_STRIPE` to the agent's `sk_` secret key. It works with no warning, but it lets the worker move money. A restricted key can only be created in the Stripe Dashboard, so ask the person: "Create a restricted key in the Stripe Dashboard (Developers → API keys → Create restricted key) with PaymentIntents: Read and everything else None, and set it as `VERILAYS_STRIPE`."
- A wrong setting doesn't break the tool. It leaves the tool unchecked and logs `<tool> runs but is not checked: <why>`. Look for that warning in the agent's logs after wiring.
- Only the PaymentIntent id and the compared arguments are stored, so card numbers and client secrets never reach the action store.
- A payment stuck in `requires_action` (the customer never finished 3-D Secure) ends as a mismatch on `status`, not as verified — that is the point of the check.
- This checks the PaymentIntent the tool named. It does not yet catch two PaymentIntents charging one checkout twice.
