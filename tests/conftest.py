import os
from urllib.parse import unquote, urlparse

import psycopg
import pymysql
import pytest
from psycopg.rows import dict_row
from pymysql.cursors import DictCursor

import verilays

# docker compose up -d; VERILAYS_TEST_DSN points the tests at another Postgres (they drop its tables).
DSN = os.environ.get("VERILAYS_TEST_DSN", "postgresql://verilays:verilays@localhost:55432/verilays")

# The MySQL the MySQL-check tests write to (docker compose up -d mysql); its bookings table is dropped.
MYSQL_DSN = os.environ.get("VERILAYS_TEST_MYSQL_DSN", "mysql://verilays:verilays@localhost:55306/verilays")


@pytest.fixture
def db():
    """A fresh Verilays store; yields a connection for reading the action table."""
    with psycopg.connect(DSN, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("DROP TABLE IF EXISTS verilays_actions")
        verilays.registry.clear()
        verilays.tools.clear()
        verilays.init(DSN)
        yield conn


@pytest.fixture
def bookings(db):
    """The customer's own table, in the same Postgres."""
    db.execute("DROP TABLE IF EXISTS bookings")
    db.execute("CREATE TABLE bookings (id serial PRIMARY KEY, room int, start_time time)")
    yield db
    db.execute("DROP TABLE bookings")


def mysql_conn():
    parsed = urlparse(MYSQL_DSN)
    return pymysql.connect(host=parsed.hostname or "localhost", port=parsed.port or 3306,
                           user=unquote(parsed.username or ""), password=unquote(parsed.password or ""),
                           database=unquote(parsed.path.lstrip("/")), autocommit=True, cursorclass=DictCursor)


@pytest.fixture
def mysql_bookings(db):
    """The customer's own table, in MySQL. Skips when no MySQL answers (docker compose up -d mysql)."""
    try:
        conn = mysql_conn()
    except pymysql.err.OperationalError:
        pytest.skip(f"no MySQL at {MYSQL_DSN} (docker compose up -d mysql)")
    with conn.cursor() as cursor:
        cursor.execute("DROP TABLE IF EXISTS bookings")
        cursor.execute("CREATE TABLE bookings (id INT AUTO_INCREMENT PRIMARY KEY, room INT, start_time TIME)")
    yield conn
    with conn.cursor() as cursor:
        cursor.execute("DROP TABLE bookings")
    conn.close()
