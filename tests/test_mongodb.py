import datetime
from types import SimpleNamespace

import pytest
from bson import Decimal128, ObjectId
from pymongo.errors import OperationFailure, ServerSelectionTimeoutError

import verilays
from verilays.checks import ConfigError, DatabaseDown
from verilays.systems import mongodb
from verilays.worker import run_once

SECOND = datetime.timedelta(seconds=1)
ORDER_ID = ObjectId("507f1f77bcf86cd799439011")
# The order the agent created. card_number is in the document but never compared,
# so it must never be read back or stored.
DOCUMENT = {"_id": ORDER_ID, "customer": "Dana", "amount": 49, "status": "paid",
            "card_number": "4111 1111 1111 1111"}
PARAMS = {"customer": "Dana", "amount": 49}
RESULT = {"order_id": str(ORDER_ID)}
URL = "mongodb://readonly:s3cret-pw@db.internal:27017/shop"


def project(document, projection):
    """What MongoDB returns for a projection: only the named fields (dotted reads into
    subdocuments), and _id unless the projection excludes it."""
    out = {}
    for field, include in projection.items():
        if not include:
            continue
        value, target = document, out
        parts = field.split(".")
        for part in parts[:-1]:
            value = value.get(part, {}) if isinstance(value, dict) else {}
            target = target.setdefault(part, {})
        if isinstance(value, dict) and parts[-1] in value:
            target[parts[-1]] = value[parts[-1]]
    if projection.get("_id", 1) and "_id" in document:
        out["_id"] = document["_id"]
    return out


class FakeCollection:
    """A collection holding `documents`; find answers like MongoDB's, projection included."""

    def __init__(self, documents, error=None):
        self.documents = documents
        self.error = error
        self.calls = []

    def find(self, query, projection, limit=0):
        self.calls.append({"query": query, "projection": projection, "limit": limit})
        if self.error is not None:
            raise self.error
        matched = [d for d in self.documents
                   if all(d.get(field) == value for field, value in query.items())]
        return [project(d, projection) for d in matched[:limit or None]]


class FakeClient:
    def __init__(self, collection):
        self.collection = collection
        self.databases = []
        self.collections = []
        self.closed = False

    def __getitem__(self, database):
        self.databases.append(database)
        client = self

        class Database:
            def __getitem__(self, name):
                client.collections.append(name)
                return client.collection

        return Database()

    def close(self):
        self.closed = True


def fake_mongo(monkeypatch, documents, error=None):
    """Point verify_from_saved at a fake MongoDB; returns (collection, clients, connect kwargs)."""
    collection = FakeCollection(documents, error)
    clients, connected = [], []

    def mongo_client(url, **kwargs):
        connected.append({"url": url, **kwargs})
        clients.append(FakeClient(collection))
        return clients[-1]

    monkeypatch.setattr(mongodb, "pymongo", SimpleNamespace(MongoClient=mongo_client))
    return collection, clients, connected


def check(documents, fields_to_compare=("customer", "amount"), **kwargs):
    """A check reading from fake documents, through the same projection the worker uses."""
    collection = FakeCollection(documents)

    def find(query, fields):
        projection = {field: 1 for field in fields}
        if "_id" not in projection:
            projection["_id"] = 0
        return collection.find(query, projection, limit=2)

    compare = fields_to_compare if isinstance(fields_to_compare, dict) else list(fields_to_compare)
    return mongodb.mongo_document_matches(find, {"_id": "order_id"}, compare, **kwargs)


def only_row(db):
    rows = db.execute("SELECT * FROM verilays_actions").fetchall()
    assert len(rows) == 1
    return rows[0]


def test_a_document_with_the_same_fields_is_verified():
    res = check([DOCUMENT])(PARAMS, RESULT, None)

    assert res.status == "verified"
    assert res.evidence == {"key": {"_id": str(ORDER_ID)}}


def test_another_amount_is_a_mismatch_with_the_diff():
    res = check([DOCUMENT])({**PARAMS, "amount": 39}, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"amount": {"expected": 39, "got": 49}}


def test_no_document_with_that_id_is_not_found():
    res = check([DOCUMENT])(PARAMS, {"order_id": str(ObjectId())}, None)

    assert res.status == "not_found"
    assert res.evidence == {"key": {"_id": res.evidence["key"]["_id"]}}


def test_two_matching_documents_are_ambiguous():
    documents = [{"_id": ObjectId(), "customer": "Dana"}, {"_id": ObjectId(), "customer": "Dana"}]
    by_customer = mongodb.mongo_document_matches(
        lambda query, fields: documents, "customer", ["customer"])

    assert by_customer({"customer": "Dana"}, {}, None).status == "ambiguous"


def test_exists_false_is_verified_once_the_document_is_gone():
    gone = check([], fields_to_compare=[], exists=False)(PARAMS, RESULT, None)
    still_there = check([DOCUMENT], fields_to_compare=[], exists=False)(PARAMS, RESULT, None)

    assert gone.status == "verified"
    assert still_there.status == "not_found"
    assert still_there.evidence == {"key": {"_id": str(ORDER_ID)}, "still_exists": True}


def test_fields_named_differently_from_the_arguments_are_checked_through_the_mapping():
    document = {**DOCUMENT, "customer_name": "Dana"}
    mapped = check([document], fields_to_compare={"customer_name": "customer", "amount": "amount"})

    assert mapped(PARAMS, RESULT, None).status == "verified"
    assert mapped({**PARAMS, "customer": "Ruth"}, RESULT, None).evidence["diff"] == {
        "customer_name": {"expected": "Ruth", "got": "Dana"}}


def test_expected_values_win_over_params_for_the_same_field():
    res = check([DOCUMENT], fields_to_compare=["status"], expected={"status": "paid"})(
        {"status": "pending"}, RESULT, None)

    assert res.status == "verified"


def test_only_the_compared_fields_are_read_and_stored():
    # card_number sits in the document; it is not compared, so it never comes back.
    res = check([DOCUMENT])({**PARAMS, "amount": 39}, RESULT, None)

    assert res.status == "mismatch"
    assert "4111" not in str(res.evidence)
    assert set(res.evidence["diff"]) == {"amount"}


def test_a_dotted_field_reads_into_a_subdocument():
    document = {**DOCUMENT, "address": {"city": "Lamongan", "street": "Secret Street 1"}}
    by_city = check([document], fields_to_compare={"address.city": "city"})

    assert by_city({"city": "Lamongan"}, RESULT, None).status == "verified"
    res = by_city({"city": "Surabaya"}, RESULT, None)
    assert res.evidence["diff"] == {"address.city": {"expected": "Surabaya", "got": "Lamongan"}}
    assert "Secret Street" not in str(res.evidence)


def test_bson_values_compare_with_the_text_the_store_saved():
    # The store keeps arguments as JSON: an ObjectId, a datetime and a Decimal arrive
    # as text, while the document holds the real BSON values.
    document = {**DOCUMENT, "customer_id": ObjectId("507f1f77bcf86cd799439012"),
                "starts_at": datetime.datetime(2026, 12, 1, 7, 0),
                "total": Decimal128("49.00")}
    params = {"customer_id": "507f1f77bcf86cd799439012",
              "starts_at": "2026-12-01T09:00:00+02:00",  # 07:00 UTC, as stored
              "total": "49.00"}

    res = check([document], fields_to_compare=["customer_id", "starts_at", "total"])(params, RESULT, None)

    assert res.status == "verified"


def test_a_bool_is_not_an_int():
    document = {**DOCUMENT, "amount": 1}

    res = check([document], fields_to_compare=["amount"])({"amount": True}, RESULT, None)

    assert res.status == "mismatch"
    assert res.evidence["diff"] == {"amount": {"expected": True, "got": 1}}


def test_a_missing_field_is_not_a_field_set_to_none():
    # MongoDB keeps "never written" and "written as null" apart; only the second
    # matches an argument of None.
    missing = check([DOCUMENT], fields_to_compare=["note"])({"note": None}, RESULT, None)
    explicit = check([{**DOCUMENT, "note": None}], fields_to_compare=["note"])({"note": None}, RESULT, None)
    nested = check([{**DOCUMENT, "address": {}}], fields_to_compare=["address.city"])(
        {"address.city": None}, RESULT, None)

    assert missing.status == "mismatch"
    assert missing.evidence["diff"] == {"note": {"expected": None, "got": "<missing>"}}
    assert explicit.status == "verified"
    assert nested.status == "mismatch"
    assert nested.evidence["diff"] == {"address.city": {"expected": None, "got": "<missing>"}}


def test_action_mongodb_saves_its_check_in_the_row_and_needs_no_verify(db):
    @verilays.action.mongodb("create_order", db="shop", collection="orders",
                             lookup_field={"_id": "order_id"}, fields_to_compare=["customer", "amount"])
    def create_order(customer, amount):
        return {"order_id": str(ORDER_ID)}

    assert create_order("Dana", 49) == {"order_id": str(ORDER_ID)}

    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    assert row["system"] == "mongodb"
    assert row["check"] == {"instance": "shop", "env_var": None, "db": "shop", "url_env": None, "collection": "orders",
                            "lookup_field": {"_id": "order_id"},
                            "fields_to_compare": {"customer": "customer", "amount": "amount"},
                            "duplicate_window": "5m", "exists": True, "expected": None}
    assert verilays.registry == {}


def test_saved_mongodb_check_fills_missing_keys_and_drops_unknown_ones():
    from verilays.systems.mongodb import MongoCheck

    old = {"db": "shop", "collection": "orders", "lookup_field": "_id", "fields_to_compare": ["customer"]}
    newer = {**old, "some_future_option": 1}

    assert MongoCheck.from_saved(old) == MongoCheck(**old)  # duplicate_window, exists, expected: defaults
    assert MongoCheck.from_saved(newer) == MongoCheck(**old)


@pytest.mark.parametrize("bad, message", [
    ({"collection": 5}, "collection must be str, got 5"),
    ({"lookup_field": 5}, "lookup_field must be str | dict, got 5"),
    ({"fields_to_compare": "customer"}, "fields_to_compare must be list | dict, got 'customer'"),
    ({"fields_to_compare": ["reason"]}, "fields_to_compare names ['reason'], which cancel_order doesn't take"),
    ({"exists": "no"}, "exists must be bool, got 'no'"),
    ({"deadline": "5 min"}, "deadline must look like '10s', '5m' or '1h'"),
])
def test_action_mongodb_with_a_bad_setting_still_runs_the_tool_unchecked(db, caplog, bad, message):
    args = {"db": "shop", "collection": "orders", "lookup_field": "_id", "fields_to_compare": [], **bad}

    @verilays.action.mongodb(**args)  # no tool_name: the warning names the function
    def cancel_order(id):
        return "cancelled"

    assert cancel_order(1) == "cancelled"
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0
    assert f"cancel_order runs but is not checked: {message}" in caplog.text


def test_action_mongodb_saves_only_the_checked_arguments_and_result_field(db):
    @verilays.action.mongodb("create_order", db="shop", collection="orders",
                             lookup_field={"_id": "order_id"}, fields_to_compare=["customer", "amount"])
    def create_order(customer, amount, card_number):
        return {"order_id": str(ORDER_ID), "receipt_url": "https://pay.example/r/secret"}

    create_order("Dana", 49, "4111 1111 1111 1111")

    row = db.execute("SELECT params, result FROM verilays_actions").fetchone()
    assert row["params"] == {"customer": "Dana", "amount": 49}
    assert row["result"] == {"order_id": str(ORDER_ID)}


def test_langgraph_mongodb_saves_only_the_checked_fields_of_the_state(db):
    @verilays.langgraph.mongodb("create_order", db="shop", collection="orders",
                                lookup_field={"_id": "order_id"}, fields_to_compare=["customer", "amount"])
    def create_order_node(state):
        return {"order_id": str(ORDER_ID), "receipt_url": "https://pay.example/r/secret"}

    state = {"customer": "Dana", "amount": 49, "card_number": "4111 1111 1111 1111"}
    assert create_order_node(state) == {"order_id": str(ORDER_ID), "receipt_url": "https://pay.example/r/secret"}

    row = db.execute("SELECT params, result FROM verilays_actions").fetchone()
    assert row["params"] == {"customer": "Dana", "amount": 49}
    assert row["result"] == {"order_id": str(ORDER_ID)}


def order_tool(**kwargs):
    @verilays.action.mongodb("create_order", collection="orders",
                             lookup_field={"_id": "order_id"},
                             fields_to_compare=["customer", "amount"], **kwargs)
    def create_order(customer, amount):
        return {"order_id": str(ORDER_ID)}

    return create_order


def test_worker_verifies_the_document_reading_only_the_compared_fields(db, monkeypatch):
    collection, clients, connected = fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.setenv("VERILAYS_MONGODB_SHOP", URL)
    order_tool(db="shop")("Dana", 49)

    run_once()

    row = only_row(db)
    assert row["status"] == "verified"
    assert row["evidence"] == {"key": {"_id": str(ORDER_ID)}}
    # The URL names the database, db= names the env var; the hex id queries as an ObjectId.
    assert clients[0].databases == ["shop"]
    assert clients[0].collections == ["orders"]
    assert collection.calls == [{"query": {"_id": ORDER_ID},
                                 "projection": {"customer": 1, "amount": 1, "_id": 0},
                                 "limit": 2}]
    # A short timeout on every leg of the connection.
    assert connected == [{"url": URL, "serverSelectionTimeoutMS": 5000,
                          "connectTimeoutMS": 5000, "socketTimeoutMS": 5000}]


def test_worker_mismatch_evidence_holds_only_the_diff(db, monkeypatch):
    fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    order_tool()("Dana", 39)

    run_once()

    row = only_row(db)
    assert row["status"] == "mismatch"
    assert row["evidence"]["diff"] == {"amount": {"expected": 39, "got": 49}}
    assert "4111" not in str(row["evidence"])


def test_document_never_saved_is_pending_then_missing(db, monkeypatch):
    fake_mongo(monkeypatch, [])
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    order_tool()("Dana", 49)
    deadline = only_row(db)["deadline_at"]

    run_once(now=deadline - SECOND)
    assert only_row(db)["status"] == "pending"

    run_once(now=deadline + 61 * SECOND)  # past the late window too
    assert only_row(db)["status"] == "missing"


def test_action_mongodb_with_url_env_reads_the_agents_own_variable(db, monkeypatch):
    fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.delenv("VERILAYS_MONGODB", raising=False)
    monkeypatch.setenv("MONGODB_URI", URL)
    order_tool(url_env="MONGODB_URI")("Dana", 49)
    assert only_row(db)["check"]["url_env"] == "MONGODB_URI"  # the name only, never the URL

    run_once()

    assert only_row(db)["status"] == "verified"


def test_action_mongodb_with_instance_reads_verilays_mongodb_instance(db, monkeypatch):
    fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.setenv("VERILAYS_MONGODB_CRM", URL)
    order_tool(instance="crm")("Dana", 49)

    run_once()

    assert only_row(db)["status"] == "verified"


def test_action_mongodb_with_env_var_reads_the_agents_own_variable(db, monkeypatch):
    fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.delenv("VERILAYS_MONGODB", raising=False)
    monkeypatch.setenv("MONGODB_URI", URL)
    order_tool(env_var="MONGODB_URI")("Dana", 49)
    assert only_row(db)["check"]["env_var"] == "MONGODB_URI"  # the name only, never the URL

    run_once()

    assert only_row(db)["status"] == "verified"


def test_a_second_call_with_the_same_values_is_a_duplicate(db, monkeypatch):
    fake_mongo(monkeypatch, [DOCUMENT])
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    create_order = order_tool()
    create_order("Dana", 49)
    create_order("Dana", 49)

    run_once()

    first, second = db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    assert [first["status"], second["status"]] == ["verified", "verified"]
    assert second["duplicate_of"] == first["action_id"]


@pytest.mark.parametrize("url", [
    "postgres://agent:s3cret-pw@db.internal:5432/shop",  # wrong scheme
    "mongodb://agent:s3cret-pw@db.internal:27017",  # no database
    "mongodb://agent:s3cret-pw@db.internal:27017/",  # empty database
    "mongodb+srv://agent:s3cret-pw@db.internal:27017/shop",  # SRV URIs take no port; pymongo rejects it
])
def test_a_bad_mongodb_url_is_a_config_error_that_never_echoes_the_url(url):
    # The ConfigError message is stored on the action row and may reach the webhook,
    # so it must name the env var without repeating the URL or its password.
    with pytest.raises(ConfigError) as raised:
        mongodb.MongoDB().connect(url, "VERILAYS_MONGODB_SHOP")

    message = str(raised.value)
    assert "VERILAYS_MONGODB_SHOP" in message
    assert "s3cret-pw" not in message
    assert url not in message


def test_a_field_under_a_compared_parent_is_not_projected_twice(monkeypatch):
    # MongoDB refuses a projection naming both "address" and "address.city".
    document = {**DOCUMENT, "address": {"city": "Lamongan"}}
    collection, _, _ = fake_mongo(monkeypatch, [document])
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    saved = {"collection": "orders", "lookup_field": {"_id": "order_id"},
             "fields_to_compare": {"address": "address", "address.city": "city"}}

    verify = mongodb.MongoDB().verify_from_saved(saved, {})
    res = verify({"address": {"city": "Lamongan"}, "city": "Lamongan"}, RESULT, None)

    assert res.status == "verified"
    assert collection.calls[0]["projection"] == {"address": 1, "_id": 0}


def test_missing_db_env_var_is_a_config_error(monkeypatch):
    monkeypatch.delenv("VERILAYS_MONGODB_SHOP", raising=False)
    saved = {"db": "shop", "collection": "orders", "lookup_field": "_id", "fields_to_compare": []}

    with pytest.raises(ConfigError) as raised:
        mongodb.MongoDB().verify_from_saved(saved, {})

    assert "VERILAYS_MONGODB_SHOP" in str(raised.value)


def test_a_database_that_never_answers_is_skipped_for_the_rest_of_the_pass(monkeypatch):
    error = ServerSelectionTimeoutError("db.internal:27017: timed out")
    _, clients, _ = fake_mongo(monkeypatch, [], error=error)
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    saved = {"collection": "orders", "lookup_field": {"_id": "order_id"}, "fields_to_compare": []}
    connections = {}

    verify = mongodb.MongoDB().verify_from_saved(saved, connections)
    with pytest.raises(ServerSelectionTimeoutError):
        verify(PARAMS, RESULT, None)

    assert connections[URL] is None
    assert clients[0].closed
    with pytest.raises(DatabaseDown):
        mongodb.MongoDB().verify_from_saved(saved, connections)


def test_a_rejected_user_is_a_config_error_that_never_echoes_the_password(monkeypatch):
    error = OperationFailure("Authentication failed.", code=18)
    fake_mongo(monkeypatch, [], error=error)
    monkeypatch.setenv("VERILAYS_MONGODB", URL)
    saved = {"collection": "orders", "lookup_field": {"_id": "order_id"}, "fields_to_compare": []}

    verify = mongodb.MongoDB().verify_from_saved(saved, {})
    with pytest.raises(ConfigError) as raised:
        verify(PARAMS, RESULT, None)

    assert "VERILAYS_MONGODB" in str(raised.value)
    assert "s3cret-pw" not in str(raised.value)
    assert URL not in str(raised.value)
