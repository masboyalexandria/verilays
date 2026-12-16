import datetime
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlparse

import pymongo
from bson import Decimal128, ObjectId
from pymongo.errors import ConfigurationError, ConnectionFailure, InvalidURI, OperationFailure

from verilays.checks import CheckResult, ConfigError, by_column, lookup_value, result_for_diff
from verilays.systems.base import System
from verilays.systems.db import DBCheck

VERILAYS_MONGODB_ENV = "VERILAYS_MONGODB"


@dataclass(kw_only=True)
class MongoCheck(DBCheck):
    """What action.mongodb saves in the action's `check`, and what the worker reads back."""
    collection: str


def _field(document, name):
    """document["address"]["city"] for "address.city"; None when any step is missing."""
    value = document
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _present(document, name):
    """Whether the document holds the field at all: a missing field and one holding
    None both read as None through _field, and the evidence says which it was."""
    value = document
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return False
        value = value[part]
    return True


def _plain(value):
    """A BSON value as JSON can store it, for the diff: ObjectId and Decimal128 as text,
    a datetime as its ISO text. Dicts and lists keep their shape."""
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, (ObjectId, Decimal128)):
        return str(value)
    if isinstance(value, datetime.datetime):
        return value.isoformat()
    return value


def _same(expected, got):
    """Whether the document's value is the one the agent passed.

    The action store keeps arguments as JSON, so a value the tool passed as an ObjectId,
    a datetime or a Decimal arrives here as text, while MongoDB holds the real thing:
    those compare by their text / moment / number. A bool is never an int, though
    Python says True == 1 and MongoDB keeps them apart.
    """
    if isinstance(expected, bool) or isinstance(got, bool):
        return type(expected) is type(got) and expected == got
    if isinstance(got, ObjectId):
        return str(got) == expected
    if isinstance(got, datetime.datetime) and isinstance(expected, str):
        try:
            moment = datetime.datetime.fromisoformat(expected)
        except ValueError:
            return False
        if moment.tzinfo is not None:
            # MongoDB stores datetimes in UTC, without a timezone.
            moment = moment.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        return moment == got
    if isinstance(got, Decimal128):
        try:
            return Decimal(str(expected)) == got.to_decimal()
        except InvalidOperation:
            return False
    return expected == got


def mongo_document_matches(find: Callable, lookup_field: str | dict, fields_to_compare: list | dict,
                           exists: bool = True, expected: dict | None = None, optional_fields=()) -> Callable:
    """Check that exactly one document matches `lookup_field` and has the `fields_to_compare` values.

    find: (query, fields) → up to two documents matching query, holding only `fields`
    (the compared ones), so nothing else in the document is ever read or stored.
    lookup_field: "_id" finds the document whose _id is result["_id"], or params["_id"]
    when the result has no "_id" (an update or delete tool that was given the id). A hex
    string matches an ObjectId _id. {"_id": "order_id"} finds _id = result["order_id"].
    fields_to_compare: ["customer"] checks that field customer = params["customer"];
    {"customer_name": "customer"} checks field customer_name = params["customer"].
    A dotted field ("address.city") reads into a subdocument.
    expected: {"status": "cancelled"} checks field status = "cancelled", for a value the tool
    sets that isn't one of its arguments. A field in both wins from expected.
    exists=False: for a delete tool. Verified once the document is gone; while it's still there
    the action stays pending until the deadline, then the worker marks it mismatch.
    """
    def check(params, result, ctx):
        # Read here, not when mongo_document_matches is called: a bad setting must fail in the worker, not the agent.
        [(lookup_column, lookup_name)] = by_column(lookup_field).items()
        compare = by_column(fields_to_compare)

        lookup = lookup_value(params, result, lookup_name)
        key = {lookup_column: lookup}
        want = {**{field: params[argument] for field, argument in compare.items()}, **(expected or {})}
        query_value = lookup
        if lookup_column == "_id" and isinstance(lookup, str) and ObjectId.is_valid(lookup):
            # Tools return the id as text; the document's _id is an ObjectId.
            query_value = ObjectId(lookup)
        documents = find({lookup_column: query_value}, list(want))

        if not exists:
            return CheckResult.not_found(key=key, still_exists=True) if documents else CheckResult.verified(key=key)
        if not documents:
            return CheckResult.not_found(key=key)
        if len(documents) > 1:
            return CheckResult.ambiguous(key=key, documents=">1")
        document = documents[0]
        diff = {}
        for field, value in want.items():
            got = _field(document, field)
            if not _same(value, got):
                diff[field] = {"expected": value, "got": _plain(got)}
                if not _present(document, field):
                    diff[field]["absent"] = True

        # No document values beyond the differences: matched values would only repeat what was claimed.
        return result_for_diff(diff, optional_fields, key=key)

    return check


# A check is a lookup by key, normally a few ms; past this the database is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5


def _database_name(url, env):
    """The database the URL names (mongodb://host:27017/shop → "shop").

    Never echo the URL in the error: it carries the password, and this message is stored
    on the action row and may be sent to the webhook. Name the env var only.
    """
    parsed = urlparse(url)
    database = unquote(parsed.path.lstrip("/"))
    if parsed.scheme not in ("mongodb", "mongodb+srv") or not database or "/" in database:
        raise ConfigError(f"{env} must look like mongodb://user:password@host:27017/database")
    return database


class MongoDB(System):
    env_prefix = VERILAYS_MONGODB_ENV
    check_class = MongoCheck

    def connect(self, value, env):
        """A client for value, with the check timeouts. MongoClient itself doesn't connect;
        the first find does, bounded by serverSelectionTimeoutMS."""
        _database_name(value, env)  # a URL naming no database is a config error, not a lookup
        try:
            return pymongo.MongoClient(
                value,
                serverSelectionTimeoutMS=CHECK_TIMEOUT_SECONDS * 1000,
                connectTimeoutMS=CHECK_TIMEOUT_SECONDS * 1000,
                socketTimeoutMS=CHECK_TIMEOUT_SECONDS * 1000,
            )
        except (InvalidURI, ConfigurationError):
            # pymongo's message can repeat the URL, password included.
            raise ConfigError(f"{env} must look like mongodb://user:password@host:27017/database") from None

    def check(self, client, check, params, result, row):
        env, url = check.read_env(self.env_prefix)
        database = _database_name(url, env)
        collection = client[database][check.collection]

        def find(query, fields):
            # Only the compared fields come back; _id stays out unless it is one of them.
            # A field under a compared parent ("address.city" next to "address") is already
            # in the parent, and MongoDB refuses a projection naming both.
            # limit=2: a second match makes the check ambiguous, like a second row does.
            projection = {field: 1 for field in fields
                          if not any(field.startswith(parent + ".") for parent in fields)}
            if "_id" not in projection:
                projection["_id"] = 0
            return list(collection.find(query, projection, limit=2))

        check_document = mongo_document_matches(find, check.lookup_field, check.fields_to_compare,
                                                check.exists, check.expected, check.optional_fields)
        try:
            return check_document(params, result, row)
        except OperationFailure as e:
            # pymongo logs in on the first find, so a wrong password shows up here, not in connect.
            if e.code == 18:  # Authentication failed: retrying with the same URL won't help.
                raise ConfigError(f"MongoDB rejected the user in {env}; set it to a read-only user's URL") from None
            raise

    def is_down(self, error):
        # Timed out or lost the connection: skip this database's other rows until the next pass,
        # or each one waits the full timeout.
        return isinstance(error, ConnectionFailure)

    def close(self, client):
        client.close()
