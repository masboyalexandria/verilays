import dataclasses

import pytest

import verilays
from verilays.checks import ConfigError
from verilays.systems import stripe as stripe_system
from verilays.worker import run_once

# The PaymentIntent the billing agent created: $49.00 from cus_123, settled.
INTENT = {
    "id": "pi_123",
    "amount": 4900,
    "amount_received": 4900,
    "currency": "usd",
    "customer": "cus_123",
    "status": "succeeded",
    "description": "Pro plan, December",
    "receipt_email": "dana@example.com",
}
PARAMS = {"amount": 4900, "currency": "usd", "customer": "cus_123"}
RESULT = {"payment_intent_id": "pi_123"}


def check(intents, fields_to_compare=("amount", "currency", "customer"), **kwargs):
    """A check reading from a fake Stripe: id → PaymentIntent dict, unknown ids → None."""
    by_id = {intent["id"]: intent for intent in intents}
    return stripe_system.payment_intent_matches(
        by_id.get, "payment_intent_id", stripe_system.by_column(list(fields_to_compare)), **kwargs)


def test_a_settled_payment_with_the_same_fields_is_verified():
    assert check([INTENT])(PARAMS, RESULT, None).status == "verified"


def test_the_currency_case_does_not_matter():
    # Stripe stores "usd"; an agent passing "USD" means the same money.
    assert check([INTENT])({**PARAMS, "currency": "USD"}, RESULT, None).status == "verified"


def test_another_amount_is_a_mismatch_with_the_diff():
    res = check([INTENT])({**PARAMS, "amount": 3900}, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"amount": {"expected": 3900, "got": 4900}}


def test_another_customer_is_a_mismatch():
    res = check([INTENT])({**PARAMS, "customer": "cus_999"}, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"customer": {"expected": "cus_999", "got": "cus_123"}}


def test_a_payment_still_processing_is_not_verified():
    # The amount is right, but the money has not settled: the status alone must hold it back.
    processing = {**INTENT, "status": "processing", "amount_received": 0}

    res = check([processing])(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"status": {"expected": "succeeded", "got": "processing"}}


def test_a_payment_waiting_on_the_customer_names_its_status():
    waiting = {**INTENT, "status": "requires_action", "amount_received": 0}

    res = check([waiting])(PARAMS, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"]["status"] == {"expected": "succeeded", "got": "requires_action"}


def test_an_authorize_only_tool_expects_requires_capture():
    authorized = {**INTENT, "status": "requires_capture", "amount_received": 0}

    res = check([authorized], expected_status="requires_capture")(PARAMS, RESULT, None)

    assert res.status == "verified"


def test_a_status_argument_wins_over_expected_status():
    authorized = {**INTENT, "status": "requires_capture", "amount_received": 0}
    params = {**PARAMS, "status": "requires_capture"}

    res = check([authorized], fields_to_compare=("amount", "status"))(params, RESULT, None)

    assert res.status == "verified"


def test_no_payment_intent_with_that_id_is_not_found():
    assert check([INTENT])(PARAMS, {"payment_intent_id": "pi_nope"}, None).status == "not_found"


def test_no_customer_claimed_but_charged_to_one_is_a_mismatch():
    result = check([INTENT])({**PARAMS, "customer": None}, RESULT, None)
    assert result.status == "mismatch"
    assert result.evidence["diff"] == {"customer": {"expected": None, "got": "cus_123"}}


def test_no_customer_claimed_and_none_in_stripe_is_verified():
    guest = {**INTENT, "customer": None}
    assert check([guest])({**PARAMS, "customer": None}, RESULT, None).status == "verified"


@pytest.mark.parametrize("bad", [
    {"lookup_field": "payment_intent_id", "fields_to_compare": ["card_number"]},   # not a PaymentIntent field
    {"lookup_field": "payment_intent_id", "fields_to_compare": ["amount"], "expected_status": "paid"},
    {"lookup_field": 42, "fields_to_compare": ["amount"]},                          # lookup_field isn't a str
    {"account": "eu", "instance": "eu", "lookup_field": "payment_intent_id", "fields_to_compare": ["amount"]},
])
def test_a_bad_setting_still_runs_the_tool_unchecked(db, bad):
    @verilays.action.stripe(**bad)
    def charge_customer(amount):
        return {"payment_intent_id": "pi_123"}

    assert charge_customer(4900) == {"payment_intent_id": "pi_123"}
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def test_saves_only_the_checked_arguments_and_the_payment_intent_id(db):
    @verilays.action.stripe(lookup_field="payment_intent_id", fields_to_compare={"amount": "amount_cents"})
    def charge_customer(amount_cents, card_number):
        return {"payment_intent_id": "pi_123", "client_secret": "pi_123_secret_abc"}

    charge_customer(4900, "4242424242424242")

    row = db.execute("SELECT action_type, params, result FROM verilays_actions").fetchone()
    assert row["action_type"] == "charge_customer"
    assert row["params"] == {"amount_cents": 4900}
    assert row["result"] == {"payment_intent_id": "pi_123"}


def test_worker_verifies_a_payment_on_the_named_account(db, monkeypatch):
    queried = []

    def retrieve(payment_intent_id):
        queried.append(payment_intent_id)
        return INTENT

    monkeypatch.setattr(stripe_system.Stripe, "connect", lambda self, value, env: retrieve)
    monkeypatch.setenv("VERILAYS_STRIPE_EU", "rk_test_eu")

    @verilays.action.stripe(account="eu", lookup_field="payment_intent_id",
                            fields_to_compare=["amount", "currency", "customer"])
    def charge_customer(amount, currency, customer):
        return {"payment_intent_id": "pi_123"}

    charge_customer(4900, "usd", "cus_123")
    run_once()

    assert db.execute("SELECT status FROM verilays_actions").fetchone()["status"] == "verified"
    assert queried == ["pi_123"]


def test_no_key_set_is_a_config_error(monkeypatch):
    monkeypatch.delenv("VERILAYS_STRIPE", raising=False)
    saved = {"account": None, "lookup_field": "payment_intent_id", "fields_to_compare": {"amount": "amount"}}
    with pytest.raises(ConfigError):
        stripe_system.Stripe().verify_from_saved(saved, {})


def test_a_rejected_key_is_a_config_error_that_never_echoes_the_key(monkeypatch):
    import stripe as stripe_sdk

    def rejected(payment_intent_id, api_key=None):
        raise stripe_sdk.AuthenticationError("Invalid API Key provided: rk_test_secret_value")

    monkeypatch.setattr(stripe_sdk.PaymentIntent, "retrieve", staticmethod(rejected))
    retrieve = stripe_system.Stripe().connect("rk_test_secret_value", "VERILAYS_STRIPE")
    with pytest.raises(ConfigError) as error:
        retrieve("pi_123")

    assert "rk_test_secret_value" not in str(error.value)


def test_a_missing_payment_intent_reads_as_none(monkeypatch):
    import stripe as stripe_sdk

    def missing(payment_intent_id, api_key=None):
        raise stripe_sdk.InvalidRequestError("No such payment_intent: 'pi_nope'", "id", http_status=404)

    monkeypatch.setattr(stripe_sdk.PaymentIntent, "retrieve", staticmethod(missing))
    retrieve = stripe_system.Stripe().connect("rk_test_x", "VERILAYS_STRIPE")
    assert retrieve("pi_nope") is None


def test_a_payment_in_the_other_mode_is_a_config_error_naming_the_variable(monkeypatch):
    import stripe as stripe_sdk

    def other_mode(payment_intent_id, api_key=None):
        raise stripe_sdk.InvalidRequestError(
            "No such payment_intent: 'pi_live'; a similar object exists in live mode, "
            "but a test mode key was used to make this request.", "id", http_status=404)

    monkeypatch.setattr(stripe_sdk.PaymentIntent, "retrieve", staticmethod(other_mode))
    retrieve = stripe_system.Stripe().connect("rk_test_x", "VERILAYS_STRIPE")
    with pytest.raises(ConfigError, match="VERILAYS_STRIPE"):
        retrieve("pi_live")


def keys_read(monkeypatch, saved_check):
    """The keys the worker connects with for one saved check: each variable holds its own name."""
    for env in ("VERILAYS_STRIPE", "VERILAYS_STRIPE_EU", "STRIPE_RESTRICTED_KEY"):
        monkeypatch.setenv(env, env)
    keys = []
    monkeypatch.setattr(stripe_system.Stripe, "connect", lambda self, value, env: keys.append(value))
    stripe_system.Stripe().verify_from_saved(saved_check, {})
    return keys


@pytest.mark.parametrize("names, key", [
    ({}, "VERILAYS_STRIPE"),
    ({"instance": "eu"}, "VERILAYS_STRIPE_EU"),
    ({"account": "eu"}, "VERILAYS_STRIPE_EU"),
    ({"env_var": "STRIPE_RESTRICTED_KEY"}, "STRIPE_RESTRICTED_KEY"),
])
def test_the_worker_reads_the_key_the_decorator_names(monkeypatch, names, key):
    check = stripe_system.StripeCheck(**names, lookup_field="payment_intent_id", fields_to_compare=["amount"])

    assert keys_read(monkeypatch, dataclasses.asdict(check)) == [key]


def test_a_row_saved_with_account_reads_that_accounts_key(monkeypatch):
    saved = {"account": "eu", "lookup_field": "payment_intent_id", "fields_to_compare": {"amount": "amount"}}

    assert keys_read(monkeypatch, saved) == ["VERILAYS_STRIPE_EU"]


def test_the_same_charge_twice_is_a_duplicate_of_the_first(db, monkeypatch):
    intents = {"pi_1": INTENT, "pi_2": {**INTENT, "id": "pi_2"}}
    monkeypatch.setattr(stripe_system.Stripe, "connect", lambda self, value, env: intents.get)
    monkeypatch.setenv("VERILAYS_STRIPE", "rk_test")
    payment_intent_ids = iter(["pi_1", "pi_2"])

    @verilays.action.stripe(lookup_field="payment_intent_id", fields_to_compare=["amount", "currency", "customer"])
    def charge_customer(amount, currency, customer):
        return {"payment_intent_id": next(payment_intent_ids)}

    charge_customer(4900, "usd", "cus_123")
    charge_customer(4900, "usd", "cus_123")  # the agent retries
    run_once()

    first, second = db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    assert (first["status"], second["status"]) == ("verified", "verified")
    assert first["duplicate_of"] is None
    assert second["duplicate_of"] == first["action_id"]
