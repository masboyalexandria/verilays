import functools
import os
from dataclasses import dataclass, fields

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value

VERILAYS_STRIPE_ENV = "VERILAYS_STRIPE"
# The PaymentIntent fields a check can compare.
PAYMENT_INTENT_FIELDS = ("amount", "amount_received", "currency", "customer", "status", "description", "receipt_email")
# Every status a PaymentIntent can be in; expected_status must be one of these.
PAYMENT_INTENT_STATUSES = ("requires_payment_method", "requires_confirmation", "requires_action",
                           "processing", "requires_capture", "canceled", "succeeded")


@dataclass(kw_only=True)
class StripeCheck:
    """What action.stripe saves in the action's `check`, and what the worker reads back."""
    account: str | None = None
    lookup_field: str
    fields_to_compare: list | dict
    expected_status: str = "succeeded"

    def __post_init__(self):
        # Type hints only warn in the editor; this makes a wrong type fail when the tool's file loads.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {f.type}, got {value!r}")
        # Saved and read back as {PaymentIntent field: argument}, whichever form was passed.
        self.fields_to_compare = by_column(self.fields_to_compare)
        for field, argument in self.fields_to_compare.items():
            if field not in PAYMENT_INTENT_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; a PaymentIntent has {', '.join(PAYMENT_INTENT_FIELDS)}")
            if not isinstance(argument, str):
                raise TypeError(f"argument names must be str, got {field!r}: {argument!r}")
        if self.expected_status not in PAYMENT_INTENT_STATUSES:
            raise ValueError(f"expected_status is {self.expected_status!r}; a PaymentIntent is one of {', '.join(PAYMENT_INTENT_STATUSES)}")

    @classmethod
    def from_saved(cls, saved):
        """Older rows miss newer keys (the defaults fill them); a newer Verilays's extra keys are dropped."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})


def _same(field, expected, got):
    if got is None:
        return False
    if field == "currency":
        # Stripe stores currencies lowercase; an agent passing "USD" means the same money.
        return str(expected).lower() == str(got).lower()
    return expected == got


def _compare(intent, fields_to_compare, expected_status, params):
    """{field: {"expected", "got"}} for each compared field the PaymentIntent has differently.
    An argument left as None isn't compared. The status is always compared: against its
    argument when fields_to_compare names one, else against expected_status — a payment
    still processing must not read as verified just because its amount is right.
    """
    expected = {}
    for field, argument in fields_to_compare.items():
        if params[argument] is not None:
            expected[field] = params[argument]
    if "status" not in expected:
        expected["status"] = expected_status

    diff = {}
    for field, value in expected.items():
        got = intent.get(field)
        if not _same(field, value, got):
            diff[field] = {"expected": value, "got": got}
    return diff


def payment_intent_matches(retrieve, lookup_field, fields_to_compare, expected_status="succeeded"):
    """Check that the PaymentIntent the tool named has the `fields_to_compare` values.

    retrieve: payment_intent_id → the PaymentIntent as a dict, or None when Stripe has no such id.
    lookup_field: "payment_intent_id" reads the id from result["payment_intent_id"] (or params).
    fields_to_compare: {PaymentIntent field: argument}, the fields in PAYMENT_INTENT_FIELDS.
    """

    def check(params, result, row):
        payment_intent_id = lookup_value(params, result, lookup_field)
        key = {"payment_intent_id": payment_intent_id}
        intent = retrieve(payment_intent_id)
        if intent is None:
            return CheckResult.not_found(key=key)
        diff = _compare(intent, fields_to_compare, expected_status, params)
        if diff:
            return CheckResult.mismatch(key=key, diff=diff)
        return CheckResult.verified(key=key)

    return check


@functools.cache
def _retrieve(env):
    """The PaymentIntent lookup, built once per key env var from the Stripe SDK.

    The key is read from `env` here and never saved or echoed: a rejected key is a
    ConfigError naming the variable, not its value.
    """
    import stripe

    api_key = os.environ[env]

    def retrieve(payment_intent_id):
        try:
            intent = stripe.PaymentIntent.retrieve(payment_intent_id, api_key=api_key)
        except stripe.InvalidRequestError as e:
            if e.http_status == 404:
                return None
            raise
        except stripe.AuthenticationError:
            raise ConfigError(f"Stripe rejected the key in {env}; set it to a restricted read-only key for this account")
        return intent.to_dict()

    return retrieve


def verify_from_saved(saved_check, connections):
    """The worker's entry: the saved StripeCheck → a verify function on the account in VERILAYS_STRIPE."""
    check = StripeCheck.from_saved(saved_check)
    # account names one of several Stripe accounts; without it, the one account's key is in VERILAYS_STRIPE.
    env = VERILAYS_STRIPE_ENV
    if check.account is not None:
        env = f"{VERILAYS_STRIPE_ENV}_{check.account.upper()}"

    if env not in os.environ:
        raise ConfigError(f"{env} is not set; set it to a restricted read-only Stripe key for the account to check")

    return payment_intent_matches(_retrieve(env), check.lookup_field, check.fields_to_compare, check.expected_status)
