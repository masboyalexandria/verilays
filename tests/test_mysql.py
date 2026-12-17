import datetime
import threading
import time

import pymysql
import pytest

import verilays
from tests.conftest import DSN, MYSQL_DSN, mysql_conn
from verilays import store
from verilays.systems import mysql
from verilays.worker import run_once

SECOND = datetime.timedelta(seconds=1)


def only_row(db):
    rows = db.execute("SELECT * FROM verilays_actions").fetchall()
    assert len(rows) == 1
    return rows[0]


def insert_booking(conn, room, start_time):
    with conn.cursor() as cursor:
        cursor.execute("INSERT INTO bookings (room, start_time) VALUES (%s, %s)", (room, start_time))
        return cursor.lastrowid


def mysql_tool(fields_to_compare=("room", "start_time"), db="bookings", **kwargs):
    """A create_booking tool that saves its check as data; no verify function, nothing in registry."""

    @verilays.action.mysql("create_booking", db=db, table="bookings",
                           lookup_field="id", fields_to_compare=list(fields_to_compare), **kwargs)
    def create_booking(room, start_time):
        with mysql_conn() as conn:
            return {"id": insert_booking(conn, room, start_time)}

    return create_booking


def test_action_mysql_saves_its_check_in_the_row_and_needs_no_verify(db):
    @verilays.action.mysql("create_booking", db="bookings", table="bookings",
                           lookup_field="id", fields_to_compare=["room", "start_time"])
    def create_booking(room, start_time):
        return {"id": 1}

    assert create_booking(4, "10:00") == {"id": 1}

    row = db.execute("SELECT * FROM verilays_actions").fetchone()
    assert row["system"] == "mysql"
    assert row["check"] == {"instance": "bookings", "env_var": None, "db": "bookings", "url_env": None, "table": "bookings", "lookup_field": {"id": "id"},
                            "fields_to_compare": {"room": "room", "start_time": "start_time"},
                            "duplicate_window": "5m",
                            "exists": True, "expected": None}
    assert verilays.registry == {}


def test_saved_mysql_check_fills_missing_keys_and_drops_unknown_ones():
    from verilays.systems.mysql import MySQLCheck

    old = {"db": "bookings", "table": "bookings", "lookup_field": "id", "fields_to_compare": ["room"]}
    newer = {**old, "some_future_option": 1}

    assert MySQLCheck.from_saved(old) == MySQLCheck(**old)  # duplicate_window, exists, expected: defaults
    assert MySQLCheck.from_saved(newer) == MySQLCheck(**old)


@pytest.mark.parametrize("bad, message", [
    ({"lookup_field": 5}, "lookup_field must be str | dict, got 5"),
    ({"lookup_field": {"id": "order_id", "ref": "order_ref"}}, "lookup_field must name one column"),
    ({"fields_to_compare": "room"}, "fields_to_compare must be list | dict, got 'room'"),
    ({"fields_to_compare": {"room": ["id"]}}, "column and argument names must be str, got 'room': ['id']"),
    ({"fields_to_compare": ["reason"]}, "fields_to_compare names ['reason'], which cancel_order doesn't take"),
    ({"fields_to_compare": {"status": "cancelled"}},
     "fields_to_compare names ['cancelled'], which cancel_order doesn't take"),
    ({"exists": "no"}, "exists must be bool, got 'no'"),
    ({"expected": "cancelled"}, "expected must be dict | None, got 'cancelled'"),
    ({"deadline": "5 min"}, "deadline must look like '10s', '5m' or '1h'"),
    ({"duplicate_window": "1d"}, "deadline must look like '10s', '5m' or '1h'"),
])
def test_action_mysql_with_a_bad_setting_still_runs_the_tool_unchecked(db, caplog, bad, message):
    args = {"db": "shop", "table": "orders", "lookup_field": "id", "fields_to_compare": [], **bad}

    @verilays.action.mysql(**args)  # no tool_name: the warning names the function
    def cancel_order(id):
        return "cancelled"

    assert cancel_order(1) == "cancelled"
    assert db.execute("SELECT count(*) AS n FROM verilays_actions").fetchone()["n"] == 0
    assert f"cancel_order runs but is not checked: {message}" in caplog.text


def test_action_mysql_saves_only_the_checked_arguments_and_result_field(db):
    @verilays.action.mysql("refund", db="shop", table="orders", lookup_field="order_id",
                           fields_to_compare=["amount"])
    def refund(order_id, amount, card_number):
        return {"order_id": order_id, "receipt_url": "https://pay.example/r/secret"}

    refund(42, 30, "4111 1111 1111 1111")

    row = db.execute("SELECT params, result FROM verilays_actions").fetchone()
    assert row["params"] == {"order_id": 42, "amount": 30}
    assert row["result"] == {"order_id": 42}


def test_langgraph_mysql_saves_only_the_checked_fields_of_the_state(db):
    @verilays.langgraph.mysql("refund", db="shop", table="orders", lookup_field={"id": "refund_id"},
                              fields_to_compare=["order_id", "amount"])
    def refund_node(state):
        return {"refund_id": 7, "receipt_url": "https://pay.example/r/secret"}

    state = {"order_id": 42, "amount": 30, "card_number": "4111 1111 1111 1111"}
    assert refund_node(state) == {"refund_id": 7, "receipt_url": "https://pay.example/r/secret"}

    row = db.execute("SELECT params, result FROM verilays_actions").fetchone()
    assert row["params"] == {"order_id": 42, "amount": 30}
    assert row["result"] == {"refund_id": 7}


def test_action_mysql_is_verified_with_only_the_db_env_var(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    mysql_tool()(room=4, start_time="10:00")

    run_once()

    row = only_row(db)
    assert row["status"] == "verified"
    assert row["evidence"] == {"key": {"id": 1}}


def test_action_mysql_with_url_env_reads_the_agents_own_variable(mysql_bookings, db, monkeypatch):
    monkeypatch.delenv("VERILAYS_MYSQL", raising=False)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)
    mysql_tool(db=None, url_env="DATABASE_URL")(room=4, start_time="10:00")
    assert only_row(db)["check"]["url_env"] == "DATABASE_URL"  # the name only, never the URL

    run_once()

    assert only_row(db)["status"] == "verified"


def test_action_mysql_with_instance_reads_verilays_mysql_instance(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_CRM", MYSQL_DSN)
    mysql_tool(db=None, instance="crm")(room=4, start_time="10:00")

    run_once()

    assert only_row(db)["status"] == "verified"


def test_action_mysql_with_env_var_reads_the_agents_own_variable(mysql_bookings, db, monkeypatch):
    monkeypatch.delenv("VERILAYS_MYSQL", raising=False)
    monkeypatch.setenv("DATABASE_URL", MYSQL_DSN)
    mysql_tool(db=None, env_var="DATABASE_URL")(room=4, start_time="10:00")
    assert only_row(db)["check"]["env_var"] == "DATABASE_URL"  # the name only, never the URL

    run_once()

    assert only_row(db)["status"] == "verified"


def test_action_mysql_without_db_reads_verilays_mysql(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL", MYSQL_DSN)
    monkeypatch.delenv("VERILAYS_MYSQL_BOOKINGS", raising=False)
    mysql_tool(db=None)(room=4, start_time="10:00")

    run_once()

    assert only_row(db)["status"] == "verified"


def test_wrong_value_is_a_mismatch_with_a_field_diff(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    mysql_tool()(room=4, start_time="10:00")
    with mysql_bookings.cursor() as cursor:
        cursor.execute("UPDATE bookings SET start_time = '11:00'")

    run_once()

    row = only_row(db)
    assert row["status"] == "mismatch"
    assert row["evidence"]["diff"] == {
        "start_time": {"expected": "10:00", "got": "11:00:00"}
    }


def test_booking_never_saved_is_pending_then_missing(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)

    @verilays.action.mysql("create_booking", db="bookings", table="bookings",
                           lookup_field="id", fields_to_compare=["room", "start_time"])
    def create_booking(room, start_time):
        return {"id": 999}  # claims success, wrote nothing

    create_booking(room=4, start_time="10:00")
    deadline = only_row(db)["deadline_at"]

    run_once(now=deadline - SECOND)
    row = only_row(db)
    assert row["status"] == "pending"
    assert row["evidence"] == {"key": {"id": 999}}

    run_once(now=deadline + 61 * SECOND)  # past the late window too
    assert only_row(db)["status"] == "missing"


def test_two_matching_rows_are_ambiguous_and_stay_pending(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)

    @verilays.action.mysql("book_room", db="bookings", table="bookings",
                           lookup_field="room", fields_to_compare=[])
    def book_room(room):
        return {"room": room}

    with mysql_bookings.cursor() as cursor:
        cursor.execute("INSERT INTO bookings (room) VALUES (4), (4)")
    book_room(4)

    run_once()

    assert only_row(db)["status"] == "pending"


def test_exists_false_is_verified_once_the_row_is_gone_and_mismatch_if_it_stays(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    insert_booking(mysql_bookings, 4, "10:00")  # id 1
    insert_booking(mysql_bookings, 5, "11:00")  # id 2

    @verilays.action.mysql("delete_booking", db="bookings", table="bookings",
                           lookup_field="id", fields_to_compare=[], exists=False)
    def delete_booking(id, really=True):
        if really:
            with mysql_conn() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("DELETE FROM bookings WHERE id = %s", (id,))
        return True

    delete_booking(id=1)
    delete_booking(id=2, really=False)  # says it deleted, row is still there
    deadline = max(r["deadline_at"] for r in db.execute("SELECT deadline_at FROM verilays_actions"))

    run_once(now=deadline - SECOND)
    by_id = lambda: {r["params"]["id"]: r for r in db.execute("SELECT * FROM verilays_actions")}
    assert by_id()[1]["status"] == "verified"
    assert by_id()[2]["status"] == "pending"

    run_once(now=deadline)
    assert by_id()[2]["status"] == "mismatch"
    assert by_id()[2]["evidence"] == {"key": {"id": 2}, "still_exists": True}


def test_expected_values_win_over_params_for_the_same_field(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    insert_booking(mysql_bookings, 1, "10:00")  # id 1
    insert_booking(mysql_bookings, 1, "11:00")  # id 2

    @verilays.action.mysql("move_to_hall", db="bookings", table="bookings", lookup_field="id",
                           fields_to_compare=["room"], expected={"room": 9})
    def move_to_hall(id, room, works=True):  # room is only a hint; the hall is always room 9
        with mysql_conn() as conn:
            with conn.cursor() as cursor:
                cursor.execute("UPDATE bookings SET room = %s WHERE id = %s", (9 if works else room, id))
        return True

    move_to_hall(id=1, room=4)
    move_to_hall(id=2, room=4, works=False)
    run_once()

    by_id = {r["params"]["id"]: r for r in db.execute("SELECT * FROM verilays_actions")}
    assert by_id[1]["status"] == "verified"
    assert by_id[2]["status"] == "mismatch"
    assert by_id[2]["evidence"]["diff"] == {"room": {"expected": 9, "got": "4"}}


def test_columns_named_differently_from_the_arguments_are_checked_through_the_mapping(
        mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)

    @verilays.action.mysql(db="bookings", table="bookings", lookup_field={"id": "booking_id"},
                           fields_to_compare={"room": "room_number", "start_time": "at"})
    def book(room_number, at, works=True):
        with mysql_conn() as conn:
            return {"booking_id": insert_booking(conn, room_number if works else 5, at)}

    book(room_number=4, at="10:00")
    book(room_number=4, at="10:00", works=False)
    run_once()

    first, second = db.execute("SELECT * FROM verilays_actions ORDER BY created_at").fetchall()
    assert first["status"] == "verified"
    assert second["status"] == "mismatch"
    assert second["evidence"] == {"key": {"id": 2}, "diff": {"room": {"expected": 4, "got": "5"}}}
    assert second["duplicate_of"] == first["action_id"]  # same room_number and at


def test_checked_mysql_connection_refuses_writes(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    mysql_tool()(room=4, start_time="10:00")
    connections = {}

    mysql.MySQL().verify_from_saved(only_row(db)["check"], connections)

    with pytest.raises(pymysql.err.OperationalError):
        with connections[MYSQL_DSN].cursor() as cursor:
            cursor.execute("INSERT INTO bookings (room) VALUES (5)")
    connections[MYSQL_DSN].close()


@pytest.mark.parametrize("url", [
    "postgres://agent:s3cret-pw@db.internal:5432/bookings",  # wrong scheme
    "mysql://agent:s3cret-pw@db.internal:3306",  # no database
    "mysql://agent:s3cret-pw@db.internal:3306/",  # empty database
])
def test_a_bad_mysql_url_is_a_config_error_that_never_echoes_the_url(url):
    # The ConfigError message is stored on the action row and may reach the webhook
    # (#197), so it must name the env var without repeating the URL or its password.
    from verilays.checks import ConfigError

    with pytest.raises(ConfigError) as raised:
        mysql.MySQL().connect(url, "VERILAYS_MYSQL_BOOKINGS")

    message = str(raised.value)
    assert "VERILAYS_MYSQL_BOOKINGS" in message
    assert "s3cret-pw" not in message
    assert url not in message


def test_missing_db_env_var_is_a_check_error_and_is_not_retried(mysql_bookings, db, monkeypatch):
    monkeypatch.delenv("VERILAYS_MYSQL_BOOKINGS", raising=False)
    mysql_tool()(room=4, start_time="10:00")

    run_once()
    run_once()

    row = only_row(db)
    assert row["status"] == "check_error"
    assert row["attempts"] == 1
    assert row["error"]


def test_wrong_mysql_password_is_a_check_error_on_every_row(mysql_bookings, db, monkeypatch):
    wrong_password = MYSQL_DSN.replace("verilays:verilays@", "verilays:not-the-password@")
    assert wrong_password != MYSQL_DSN, f"expected the password 'verilays' in {MYSQL_DSN}"
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", wrong_password)
    create_booking = mysql_tool()
    create_booking(room=4, start_time="10:00")
    create_booking(room=5, start_time="11:00")

    run_once()

    rows = db.execute("SELECT status, error FROM verilays_actions").fetchall()
    assert [row["status"] for row in rows] == ["check_error", "check_error"]
    assert all("not-the-password" not in row["error"] for row in rows)


def test_a_failed_query_does_not_break_the_next_check_on_the_same_database(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)

    @verilays.action.mysql("wrong_table", db="bookings", table="no_such_table",
                           lookup_field="id", fields_to_compare=[])
    def wrong_table():
        return {"id": 1}

    wrong_table()
    mysql_tool()(room=4, start_time="10:00")

    run_once()

    rows = {r["action_type"]: r for r in db.execute("SELECT * FROM verilays_actions")}
    assert rows["wrong_table"]["status"] == "pending"
    assert rows["wrong_table"]["error"]
    assert rows["create_booking"]["status"] == "verified"


def test_one_connection_per_database_per_pass(mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    create_booking = mysql_tool()
    for room in (1, 2, 3):
        create_booking(room=room, start_time="10:00")

    opened = []
    real_connect = pymysql.connect

    def counting_connect(*args, **kwargs):
        opened.append(kwargs.get("host"))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(pymysql, "connect", counting_connect)
    run_once()

    assert len(opened) == 1  # the bookings DB once for all 3 rows (the store is Postgres)
    statuses = [r["status"] for r in db.execute("SELECT status FROM verilays_actions")]
    assert statuses == ["verified"] * 3


def test_a_hanging_query_times_out_and_the_rest_of_that_database_waits_for_the_next_pass(
        mysql_bookings, db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", MYSQL_DSN)
    monkeypatch.setattr(mysql, "CHECK_TIMEOUT_SECONDS", 1)
    create_booking = mysql_tool()
    create_booking(room=1, start_time="10:00")
    create_booking(room=2, start_time="10:00")

    with mysql_conn() as lock_conn:
        with lock_conn.cursor() as cursor:
            cursor.execute("LOCK TABLES bookings WRITE")  # every SELECT on it waits
        # If the worker had no timeout it would wait for this lock; release it after 10s so the
        # test fails on the asserts instead of hanging.
        def unlock():
            with lock_conn.cursor() as cursor:
                cursor.execute("UNLOCK TABLES")

        safety_release = threading.Timer(10, unlock)
        safety_release.start()
        run_once()
        safety_release.cancel()
        unlock()

    rows = {r["params"]["room"]: r for r in db.execute("SELECT * FROM verilays_actions")}
    assert rows[1]["status"] == "pending"
    assert rows[1]["error"]
    assert rows[2]["attempts"] == 0  # not tried: its database already timed out in this pass

    run_once()  # the lock is gone

    statuses = [r["status"] for r in db.execute("SELECT status FROM verilays_actions")]
    assert statuses == ["verified", "verified"]


def test_a_database_that_never_answers_times_out_once_per_pass(db, monkeypatch):
    monkeypatch.setenv("VERILAYS_MYSQL_BOOKINGS", "mysql://u@10.255.255.1/bookings")
    monkeypatch.setattr(mysql, "CHECK_TIMEOUT_SECONDS", 2)
    for _ in range(2):
        store.insert_action(DSN, "create_booking", "mysql", {"room": 4}, {"id": 1},
                            check={"db": "bookings", "table": "bookings", "lookup_field": "id",
                                   "fields_to_compare": []})

    started = time.monotonic()
    run_once()

    assert time.monotonic() - started < 5  # without connect_timeout the OS waits ~75s
    attempts = sorted(r["attempts"] for r in db.execute("SELECT attempts FROM verilays_actions"))
    assert attempts == [0, 1]  # the first row timed out, the second wasn't tried


@pytest.fixture
def guests(mysql_bookings):
    """A guests table with a text column in MySQL 8's default collation, which ignores case and accents."""
    with mysql_bookings.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS guests")
        cursor.execute("CREATE TABLE guests (id INT AUTO_INCREMENT PRIMARY KEY, room INT, name VARCHAR(50))"
                       " COLLATE utf8mb4_0900_ai_ci")
        cursor.execute("INSERT INTO guests (room, name) VALUES (12, 'jose')")
        guest_id = cursor.lastrowid
    yield guest_id
    with mysql_bookings.cursor() as cursor:
        cursor.execute("DROP TABLE guests")


@pytest.mark.parametrize("params, field", [
    ({"room": "12 B", "name": "jose"}, "room"),   # MySQL would read "12 B" as 12
    ({"room": 12, "name": "José"}, "name"),       # the collation would ignore the accent
    ({"room": 12, "name": "JOSE"}, "name"),       # ...and the case
])
def test_a_value_mysql_would_loosely_equal_is_a_mismatch(guests, params, field):
    check = mysql.mysql_row_matches(mysql_conn, "guests", "id", ["room", "name"])

    result = check(params, {"id": guests}, None)

    assert result.status == "mismatch"
    assert list(result.evidence["diff"]) == [field]


def test_the_same_value_written_another_way_still_matches(mysql_bookings):
    booking_id = insert_booking(mysql_bookings, 4, "10:00")
    check = mysql.mysql_row_matches(mysql_conn, "bookings", "id", ["room", "start_time"])

    assert check({"room": "4", "start_time": "10:00"}, {"id": booking_id}, None).status == "verified"
