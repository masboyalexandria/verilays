"""The action store connection always reads text as utf8 (#278).

On a SQL_ASCII store psycopg returns text as bytes unless client_encoding is set,
so the worker reported `unknown system b'postgres'` for rows it wrote itself.
"""

from verilays import mcp, report, store


def capture_connect(monkeypatch):
    calls = []

    def fake_connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return "connection"

    monkeypatch.setattr(store.psycopg, "connect", fake_connect)
    return calls


def test_store_connect_sets_client_encoding_utf8(monkeypatch):
    calls = capture_connect(monkeypatch)

    assert store.connect("postgresql://host/db") == "connection"
    assert calls == [("postgresql://host/db", {"client_encoding": "utf8"})]


def test_store_connect_keeps_other_options_and_wins_over_a_caller_encoding(monkeypatch):
    calls = capture_connect(monkeypatch)

    store.connect("postgresql://host/db", connect_timeout=5, client_encoding="latin1")

    assert calls == [("postgresql://host/db",
                      {"connect_timeout": 5, "client_encoding": "utf8"})]


class _EmptyStore:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, *args):
        return self

    def fetchall(self):
        return []


def test_report_and_mcp_read_the_store_through_the_utf8_connection(monkeypatch):
    seen = []

    def fake_store_connect(dsn, **kwargs):
        seen.append((dsn, kwargs))
        return _EmptyStore()

    monkeypatch.setattr(report, "store_connect", fake_store_connect)
    monkeypatch.setattr(mcp, "store_connect", fake_store_connect)

    assert report.report("postgresql://host/db") == "no actions recorded"
    mcp.connect_read_only("postgresql://host/db")

    assert [dsn for dsn, _ in seen] == ["postgresql://host/db"] * 2
    assert seen[1][1]["options"] == "-c default_transaction_read_only=on"
