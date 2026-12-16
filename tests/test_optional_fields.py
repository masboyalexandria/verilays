import datetime
import logging

import pytest

import verilays
from tests.conftest import DSN
from tests.test_report import seed
from verilays.mcp import summary
from verilays.systems import mongodb, stripe as stripe_system
from verilays.worker import run_once

# A settled PaymentIntent whose description Stripe reformatted on the way in.
INTENT = {"id": "pi_123", "amount": 4900, "currency": "usd", "customer": "cus_123",
          "status": "succeeded", "description": "Pro plan, December"}
PARAMS = {"amount": 4900, "description": "  Pro plan, December  "}
RESULT = {"payment_intent_id": "pi_123"}


def stripe_check(optional_fields=("description",), intent=INTENT):
    return stripe_system.payment_intent_matches(
        lambda payment_intent_id: intent, "payment_intent_id",
        {"amount": "amount", "description": "description"}, optional_fields=list(optional_fields))


def test_an_optional_difference_alone_verifies_and_is_recorded():
    res = stripe_check()(PARAMS, RESULT, None)

    assert res.status == "verified"
    assert res.evidence == {"key": RESULT, "optional_differences": {
        "description": {"expected": "  Pro plan, December  ", "got": "Pro plan, December"}}}


def test_a_required_difference_is_a_mismatch_and_diff_holds_only_required_fields():
    res = stripe_check()({**PARAMS, "amount": 3900}, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"amount": {"expected": 3900, "got": 4900}}
    assert res.evidence["optional_differences"] == {
        "description": {"expected": "  Pro plan, December  ", "got": "Pro plan, December"}}


def test_no_optional_fields_declared_is_identical_to_before():
    res = stripe_check(optional_fields=())({**PARAMS, "description": "Pro plan, December"}, RESULT, None)

    assert res.status == "verified"
    assert res.evidence == {"key": RESULT}
    assert stripe_check(optional_fields=())(PARAMS, RESULT, None).status == "mismatch"


def test_an_optional_field_absent_from_the_record_verifies_and_says_absent():
    # MongoDB: the document has no notes field at all, which is not the same as
    # holding a different notes value (a renamed field looks like this too).
    document = {"customer": "Dana", "amount": 49}
    check = mongodb.mongo_document_matches(
        lambda query, fields: [document], "customer", ["customer", "amount", "notes"],
        optional_fields=["notes"])

    res = check({"customer": "Dana", "amount": 49, "notes": "gift wrap"}, {"customer": "Dana"}, None)

    assert res.status == "verified"
    assert res.evidence["optional_differences"] == {
        "notes": {"expected": "gift wrap", "got": None, "absent": True}}


def test_a_calendar_title_difference_verifies_when_title_is_optional():
    from tests.test_google_calendar import EVENT, SEVEN_UTC, FakeCalendar
    from verilays.systems import google_calendar

    check = google_calendar.calendar_event_matches(
        FakeCalendar([EVENT]), "bookings@group.calendar.google.com", "event_id",
        {"start": "start", "title": "title"}, optional_fields=["title"])
    res = check({"start": SEVEN_UTC, "title": "intro call"}, {"event_id": "evt1"}, None)

    assert res.status == "verified"
    assert res.evidence["optional_differences"] == {
        "title": {"expected": "intro call", "got": "Intro call"}}


def test_a_mews_guests_difference_verifies_when_guests_is_optional():
    from tests.test_mews import PARAMS as MEWS_PARAMS, RESULT as MEWS_RESULT, RESERVATION, check as mews_check

    family = {**RESERVATION, "PersonCounts": [{"AgeCategoryId": "adult", "Count": 2},
                                              {"AgeCategoryId": "child", "Count": 1}]}
    res = mews_check([family], optional_fields=["guests"])(MEWS_PARAMS, MEWS_RESULT, None)

    assert res.status == "verified"
    assert res.evidence["optional_differences"] == {"guests": {"expected": 2, "got": 3}}


def test_a_custom_finder_optional_difference_verifies():
    records = {7: {"amount": 49, "notes": "appended by another service"}}

    @verilays.action.custom(find=records.get, lookup_field="id",
                            fields_to_compare=["amount", "notes"], optional_fields=["notes"])
    def create_order(amount, notes):
        return {"id": 7}

    # The decorator's verify is what the worker calls; reach it through the registry.
    verify = verilays.registry["create_order"]["verify"]
    res = verify({"amount": 49, "notes": "gift wrap"}, {"id": 7}, None)

    assert res.status == "verified"
    assert res.evidence["optional_differences"] == {
        "notes": {"expected": "gift wrap", "got": "appended by another service"}}


@pytest.mark.parametrize("decorate, message", [
    # A typo: the field the user believes is watched would never be watched.
    (lambda fn: verilays.action.stripe(lookup_field="payment_intent_id",
                                       fields_to_compare=["amount", "description"],
                                       optional_fields=["descripton"])(fn),
     "optional_fields names 'descripton', which is not in fields_to_compare"),
    # The argument's name where the record's differs is the same mistake.
    (lambda fn: verilays.action.postgres(table="orders", lookup_field="id",
                                         fields_to_compare={"notes_text": "notes"},
                                         optional_fields=["notes"])(fn),
     "optional_fields names 'notes', which is not in fields_to_compare (notes_text)"),
    # Stripe's status is always checked; it cannot be demoted.
    (lambda fn: verilays.action.stripe(lookup_field="payment_intent_id",
                                       fields_to_compare=["amount", "status"],
                                       optional_fields=["status"])(fn),
     "status is always checked and cannot be in optional_fields"),
    # Mews's state is always checked; it cannot be demoted.
    (lambda fn: verilays.action.mews(lookup_field="reservation_id",
                                     fields_to_compare=["arrival", "state"],
                                     optional_fields=["state"])(fn),
     "state is always checked and cannot be in optional_fields"),
    # Without an event id, start and attendee_email find the event.
    (lambda fn: verilays.action.google_calendar(fields_to_compare=["start", "attendee_email", "title"],
                                                optional_fields=["start"])(fn),
     "cannot be in optional_fields"),
    # A delete check compares no fields.
    (lambda fn: verilays.action.postgres(table="orders", lookup_field="id",
                                         fields_to_compare=["notes"], optional_fields=["notes"],
                                         exists=False)(fn),
     "optional_fields needs exists=True"),
])
def test_a_bad_optional_fields_setting_still_runs_the_tool_unchecked(db, caplog, decorate, message):
    def tool(amount=4900, notes="gift wrap", arrival="2027-02-12", start="2026-12-01T09:00:00+02:00",
             attendee_email="dana@example.com", title="Intro", description="Pro plan", status="succeeded",
             state="Confirmed"):
        return {"id": 1, "payment_intent_id": "pi_123", "reservation_id": "r1"}

    with caplog.at_level(logging.WARNING, logger="verilays"):
        assert decorate(tool)()["id"] == 1

    assert message in caplog.text
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0


def orders(db):
    db.execute("DROP TABLE IF EXISTS orders")
    db.execute("CREATE TABLE orders (id serial PRIMARY KEY, amount int, notes text)")
    return db


def test_worker_verifies_an_optional_difference_without_waiting_for_the_late_window(db, monkeypatch):
    orders(db)
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)

    @verilays.action.postgres(table="orders", lookup_field="id",
                              fields_to_compare=["amount", "notes"], optional_fields=["notes"],
                              deadline="1m")
    def create_order(amount, notes):
        row = db.execute("INSERT INTO orders (amount, notes) VALUES (%s, %s) RETURNING id",
                         (amount, "gift wrap (appended by fulfilment)")).fetchone()
        return {"id": row["id"]}

    create_order(49, "gift wrap")
    run_once()

    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    # Verified on the first pass, exactly like a clean verified: the optional
    # difference does not hold the action in recheck until the late deadline.
    assert row["status"] == "verified"
    assert row["evidence"]["optional_differences"] == {
        "notes": {"expected": "gift wrap", "got": "gift wrap (appended by fulfilment)"}}
    assert "diff" not in row["evidence"]

    # Past the deadline it is final and is not read again, optional drift or not.
    db.execute("UPDATE orders SET notes = 'changed again'")
    run_once(now=row["deadline_at"] + datetime.timedelta(seconds=1))
    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    assert row["status"] == "verified"
    assert row["attempts"] == 1


def test_a_different_optional_value_does_not_hide_a_duplicate(db, monkeypatch):
    orders(db)
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)

    @verilays.action.postgres(table="orders", lookup_field="id",
                              fields_to_compare=["amount", "notes"], optional_fields=["notes"])
    def create_order(amount, notes):
        row = db.execute("INSERT INTO orders (amount, notes) VALUES (%s, %s) RETURNING id",
                         (amount, notes)).fetchone()
        return {"id": row["id"]}

    create_order(49, "gift wrap")
    create_order(49, "no wrap")  # same required values, different optional notes
    run_once()

    rows = db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    assert rows[0]["duplicate_of"] is None
    assert rows[1]["duplicate_of"] == rows[0]["action_id"]


def test_summary_counts_optional_differences_apart_from_by_field(db):
    past = 180  # final: past the deadline and its late window
    optional = {"optional_differences": {"notes": {"expected": "gift wrap", "got": "gift wrap!"}}}
    seed(db, "create_order", "verified", seconds_ago=past, evidence=optional)
    newest = seed(db, "create_order", "verified", seconds_ago=past - 10, evidence=optional)
    seed(db, "create_order", "mismatch", seconds_ago=past,
         evidence={"diff": {"amount": {"expected": 49, "got": 39}}, **optional})
    seed(db, "create_order", "verified", seconds_ago=past)  # clean: no optional difference

    tool = summary(DSN)["create_order"]

    assert tool["verified"] == 3
    assert tool["optional_differences"] == {
        "notes": {"count": 3, "example_action_id": str(newest)}}
    # The optional field never counts as a failure.
    assert tool["needs_attention"]["mismatch"]["by_field"].keys() == {"amount"}


def test_summary_without_optional_differences_has_no_optional_key(db):
    seed(db, "create_order", "verified", seconds_ago=180)

    assert "optional_differences" not in summary(DSN)["create_order"]
