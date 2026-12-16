from dataclasses import dataclass

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value, result_for_diff
from verilays.systems.base import System, SystemCheck

VERILAYS_STRIPE_ENV = "VERILAYS_STRIPE"
# The PaymentIntent fields a check can compare.
PAYMENT_INTENT_FIELDS = ("amount", "amount_received", "currency", "customer", "status", "description", "receipt_email")
# Every status a PaymentIntent can be in; expected_status must be one of these.
PAYMENT_INTENT_STATUSES = ("requires_payment_method", "requires_confirmation", "requires_action",
                           "processing", "requires_capture", "canceled", "succeeded")


@dataclass(kw_only=True)
class StripeCheck(SystemCheck):
    """What action.stripe saves in the action's `check`, and what the worker reads back.

    account is the old name of instance. Both names are saved with the same value,
    so a worker from before instance still reads the row.
    """
    account: str | None = None
    expected_status: str = "succeeded"

    def __post_init__(self):
        if self.account is not None and self.instance is not None:
            raise ValueError("pass account or instance, not both; account is the old name of instance")
        if self.account is not None:
            self.instance = self.account
        super().__post_init__()
        self.account = self.instance
        for field in self.fields_to_compare:
            if field not in PAYMENT_INTENT_FIELDS:
                raise ValueError(f"fields_to_compare names {field!r}; a PaymentIntent has {', '.join(PAYMENT_INTENT_FIELDS)}")
        if "status" in self.optional_fields:
            # The status is the failure this check exists to catch (a payment still
            # processing); demoting it would verify exactly that.
            raise ValueError("status is always checked and cannot be in optional_fields")
        if self.expected_status not in PAYMENT_INTENT_STATUSES:
            raise ValueError(f"expected_status is {self.expected_status!r}; a PaymentIntent is one of {', '.join(PAYMENT_INTENT_STATUSES)}")

    @classmethod
    def from_saved(cls, saved):
        """A row saved with both names reads the new one; a row from before instance has only account."""
        saved = dict(saved)
        if "instance" in saved:
            saved.pop("account", None)
        return super().from_saved(saved)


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


def payment_intent_matches(retrieve, lookup_field: str | dict, fields_to_compare, expected_status="succeeded",
                           optional_fields=()):
    """Check that the PaymentIntent the tool named has the `fields_to_compare` values.

    retrieve: payment_intent_id → the PaymentIntent as a dict, or None when Stripe has no such id.
    lookup_field: "payment_intent_id" reads the id from result["payment_intent_id"] (or params);
    {"payment_intent_id": "intent_id"} reads it from result["intent_id"].
    fields_to_compare: {PaymentIntent field: argument}, the fields in PAYMENT_INTENT_FIELDS.
    """

    def check(params, result, row):
        [(_, lookup_name)] = by_column(lookup_field).items()
        payment_intent_id = lookup_value(params, result, lookup_name)
        key = {"payment_intent_id": payment_intent_id}
        intent = retrieve(payment_intent_id)
        if intent is None:
            return CheckResult.not_found(key=key)
        diff = _compare(intent, fields_to_compare, expected_status, params)
        return result_for_diff(diff, optional_fields, key=key)

    return check


class Stripe(System):
    env_prefix = VERILAYS_STRIPE_ENV
    check_class = StripeCheck

    def connect(self, value, env):
        """The PaymentIntent lookup for the key in `value`. Stripe doesn't connect until the first retrieve.

        The key is never saved or echoed: a rejected key is a ConfigError naming the variable, not its value.
        """
        import stripe

        def retrieve(payment_intent_id):
            try:
                intent = stripe.PaymentIntent.retrieve(payment_intent_id, api_key=value)
            except stripe.InvalidRequestError as e:
                if e.http_status == 404:
                    return None
                raise
            except stripe.AuthenticationError:
                raise ConfigError(f"Stripe rejected the key in {env}; set it to a restricted read-only key for this account") from None
            return intent.to_dict()

        return retrieve

    def check(self, retrieve, check, params, result, row):
        check_payment = payment_intent_matches(retrieve, check.lookup_field, check.fields_to_compare,
                                               check.expected_status, check.optional_fields)
        return check_payment(params, result, row)
