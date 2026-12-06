import contextlib
import os
from collections.abc import Callable
from dataclasses import dataclass, fields
from urllib.parse import unquote, urlparse

import pymysql
from pymysql.cursors import DictCursor

from verilays.checks import CheckResult, ConfigError, DatabaseDown, by_column, lookup_value

VERILAYS_MYSQL_ENV = "VERILAYS_MYSQL"


@dataclass(kw_only=True)
class MySQLCheck:
    """What action.mysql saves in the action's `check`, and what the worker reads back."""
    table: str
    db: str | None = None
    lookup_field: str | dict
    fields_to_compare: list | dict
    duplicate_window: str = "1m"
    exists: bool = True
    expected: dict | None = None

    def __post_init__(self):
        # Type hints only warn in the editor; this makes a wrong type fail when the tool's file loads.
        for f in fields(self):
            value = getattr(self, f.name)
            if not isinstance(value, f.type):
                raise TypeError(f"{f.name} must be {getattr(f.type, '__name__', f.type)}, got {value!r}")
        # Saved and read back as {column: argument}, whichever form was passed.
        self.lookup_field = by_column(self.lookup_field)
        if len(self.lookup_field) != 1:
            raise ValueError(f"lookup_field must name one column, got {self.lookup_field!r}")
        self.fields_to_compare = by_column(self.fields_to_compare)
        for column, argument in {**self.lookup_field, **self.fields_to_compare}.items():
            if not isinstance(column, str) or not isinstance(argument, str):
                raise TypeError(f"column and argument names must be str, got {column!r}: {argument!r}")

    @classmethod
    def from_saved(cls, saved):
        """Older rows miss newer keys (the defaults fill them); a newer Verilays's extra keys are dropped."""
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in saved.items() if k in known})


def _ident(name: str) -> str:
    """A table or column name, quoted MySQL's way: backticks, with any backtick inside doubled."""
    return "`" + name.replace("`", "``") + "`"


def mysql_row_matches(connect: Callable, table: str, lookup_field: str | dict, fields_to_compare: list | dict,
                      exists: bool = True, expected: dict | None = None) -> Callable:
    """Check that exactly one row in `table` matches `lookup_field` and has the `fields_to_compare` values.

    lookup_field: "id" finds the row where column id = result["id"], or params["id"]
    when the result has no "id" (an update or cancel tool that was given the id).
    {"id": "booking_id"} finds column id = result["booking_id"] (or params["booking_id"]).
    fields_to_compare: ["room"] checks that column room = params["room"];
    {"room_id": "room"} checks that column room_id = params["room"].
    expected: {"status": "cancelled"} checks column status = "cancelled", for a value the tool
    sets that isn't one of its arguments. A field in both wins from expected.
    exists=False: for a delete tool. Verified once the row is gone; while it's still there
    the action stays pending until the deadline, then the worker marks it mismatch.
    """
    def check(params, result, ctx):
        # Read here, not when mysql_row_matches is called: a bad setting must fail in the worker, not the agent.
        [(lookup_column, lookup_name)] = by_column(lookup_field).items()
        compare = by_column(fields_to_compare)

        lookup = lookup_value(params, result, lookup_name)
        key = {lookup_column: lookup}
        want = {**{column: params[argument] for column, argument in compare.items()}, **(expected or {})}
        # MySQL does the comparing, so "10:00" matches a TIME column holding 10:00:00.
        # <=> is MySQL's null-safe equals: NULL matches NULL, where = would match nothing.
        # Each field comes back twice: room (the value as text) and room_matches (1 or 0).
        cols = ", ".join(
            f"CAST({_ident(f)} AS CHAR) AS {_ident(f)}, {_ident(f)} <=> %s AS {_ident(f + '_matches')}"
            for f in want
        ) if want else "1"
        query = f"SELECT {cols} FROM {_ident(table)} WHERE {_ident(lookup_column)} = %s LIMIT 2"
        with connect() as conn:
            with conn.cursor(DictCursor) as cursor:
                cursor.execute(query, [*want.values(), lookup])
                rows = cursor.fetchall()

        if not exists:
            return CheckResult.not_found(key=key, still_exists=True) if rows else CheckResult.verified(key=key)
        if not rows:
            return CheckResult.not_found(key=key)
        if len(rows) > 1:
            return CheckResult.ambiguous(key=key, rows=">1")
        row = rows[0]
        diff = {}
        for f in want:
            if not row[f + "_matches"]:
                diff[f] = {"expected": want[f], "got": row[f]}

        if diff:
            return CheckResult.mismatch(key=key, diff=diff)
        return CheckResult.verified(key=key)  # no row values: they'd only repeat what matched

    return check


# A check is a lookup by key, normally a few ms; past this the database is stuck, not slow.
CHECK_TIMEOUT_SECONDS = 5

# OperationalErrors that mean the connection or the server, not the query: can't connect
# (2002/2003), lost connection (2006/2013/2055), lock wait timeout (1205), the statement
# timeout above (3024), query interrupted (1317). A wrong column (1054) or table (1146)
# is not one of these: it fails this row's check only, so the next row still gets checked.
_CONNECTION_ERRORS = {2002, 2003, 2006, 2013, 2055, 1205, 3024, 1317}


def _connect(url, env):
    """Open url (mysql://user:password@host:port/database) read-only, with the check timeouts."""
    parsed = urlparse(url)
    database = unquote(parsed.path.lstrip("/"))
    if parsed.scheme not in ("mysql", "mysql+pymysql") or not database:
        raise ConfigError(f"{env} must look like mysql://user:password@host:3306/database, got {url!r}")
    conn = pymysql.connect(
        host=parsed.hostname or "localhost",
        port=parsed.port or 3306,
        user=unquote(parsed.username or ""),
        password=unquote(parsed.password or ""),
        database=database,
        autocommit=True,
        connect_timeout=CHECK_TIMEOUT_SECONDS,
        read_timeout=CHECK_TIMEOUT_SECONDS,
        write_timeout=CHECK_TIMEOUT_SECONDS,
    )
    with conn.cursor() as cursor:
        # read-only: MySQL refuses writes in a read-only transaction even if the URL's user could write.
        cursor.execute("SET SESSION TRANSACTION READ ONLY")
        try:
            cursor.execute(f"SET SESSION MAX_EXECUTION_TIME = {CHECK_TIMEOUT_SECONDS * 1000}")
        except pymysql.err.OperationalError:
            pass  # MariaDB spells it max_statement_time; read_timeout still bounds the check
    return conn


def verify_from_saved(saved_check, connections):
    """The worker's entry: the saved MySQLCheck → a verify function on this pass's connection."""
    check = MySQLCheck.from_saved(saved_check)
    # db names one of several databases; without it, the one database is in VERILAYS_MYSQL.

    env = VERILAYS_MYSQL_ENV

    if check.db is not None:
        env = f"{VERILAYS_MYSQL_ENV}_{check.db.upper()}"

    if env not in os.environ:
        raise ConfigError(f"{env} is not set; set it to the URL of the database to check")

    url = os.environ[env]
    if url in connections and connections[url] is None:
        raise DatabaseDown(f"the database in {env} didn't answer earlier in this pass")
    if url not in connections:
        try:
            # autocommit: a failed query (say, a wrong table) must not abort the next row's check.
            connections[url] = _connect(url, env)
        except pymysql.err.OperationalError:
            connections[url] = None
            raise
    conn = connections[url]

    # nullcontext: mysql_row_matches's `with` uses the pass's connection without closing it.
    check_row = mysql_row_matches(lambda: contextlib.nullcontext(conn), check.table, check.lookup_field,
                                  check.fields_to_compare, check.exists, check.expected)

    def verify(params, result, ctx):
        try:
            return check_row(params, result, ctx)
        except pymysql.err.OperationalError as e:
            if e.args and e.args[0] in _CONNECTION_ERRORS:
                # Timed out or lost the connection: skip this database's other rows until the next pass,
                # or each one waits the full timeout.
                conn.close()
                connections[url] = None
            raise

    return verify
