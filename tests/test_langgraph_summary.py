import asyncio
import threading

import psycopg
import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

import verilays
from tests.conftest import DSN


class FakeModel(GenericFakeChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def model_calling(*tool_names):
    """A model that calls these tools at once, then answers."""
    calls = [{"name": name, "args": {"room": 4}, "id": name} for name in tool_names]
    return FakeModel(messages=iter([AIMessage(content="", tool_calls=calls), AIMessage(content="done")]))


def insert_booking(room):
    with psycopg.connect(DSN) as conn:
        return conn.execute("INSERT INTO bookings (room, start_time) VALUES (%s, '10:00') RETURNING id",
                            (room,)).fetchone()[0]


@tool
@verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
def book(room: int) -> dict:
    """Book a room."""
    return {"id": insert_booking(room)}


@tool
@verilays.action.postgres(table="bookings", lookup_field="id", fields_to_compare=["room"], check_now=True)
def book_wrong_room(room: int) -> dict:
    """Book a room, but the wrong one."""
    return {"id": insert_booking(room + 1)}


@tool
def unchecked(room: int) -> dict:
    """A tool without check_now."""
    return {"room": room}


@pytest.fixture
def setup(bookings, monkeypatch):
    monkeypatch.setenv("VERILAYS_POSTGRES", DSN)
    monkeypatch.setattr(verilays, "CHECK_NOW_SECONDS", 0.5)
    token = verilays._checks.set(None)
    yield
    verilays._checks.reset(token)
    for connections in verilays._connections.values():
        for conn in connections.values():
            conn.close()
    verilays._connections.clear()


def agent_calling(*tool_names):
    tools = {"book": book, "book_wrong_room": book_wrong_room, "unchecked": unchecked}
    return create_agent(model_calling(*tool_names), tools=[tools[name] for name in tool_names],
                        middleware=[verilays.langgraph.Summary()])


def notes(result):
    return [m.content for m in result["messages"] if isinstance(m, HumanMessage)][1:]


def run_agent(*tool_names):
    """Invoke an agent whose model calls these tools; the notes it was given. No start_run: the middleware is enough."""
    result = agent_calling(*tool_names).invoke({"messages": [("user", "book room 4")]})
    return notes(result)


def test_parallel_tools_both_reach_the_note(setup):
    [note] = run_agent("book", "book_wrong_room")

    assert "book (" in note
    assert "book_wrong_room (" in note


def test_ainvoke_with_parallel_tools_reaches_the_note(setup):
    agent = agent_calling("book", "book_wrong_room")

    [note] = notes(asyncio.run(agent.ainvoke({"messages": [("user", "book room 4")]})))

    assert "book (" in note
    assert "book_wrong_room (" in note


def test_two_runs_at_once_dont_mix(setup):
    notes_by_tool = {}

    def run(tool_name):
        notes_by_tool[tool_name] = run_agent(tool_name)

    threads = [threading.Thread(target=run, args=(name,)) for name in ("book", "book_wrong_room")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    [book_note] = notes_by_tool["book"]
    [wrong_note] = notes_by_tool["book_wrong_room"]
    assert "book_wrong_room" not in book_note
    assert "book (" not in wrong_note


def test_a_round_with_no_check_now_tool_adds_nothing(setup):
    assert run_agent("unchecked") == []


def test_a_failing_note_adds_nothing_and_the_run_finishes(setup, monkeypatch):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(verilays, "summary", broken)

    assert run_agent("book") == []


def test_summary_node_adds_the_note_for_a_hand_built_graph(setup):
    verilays.start_run()
    verilays._checks.get().append({"tool": "book", "status": "confirmed", "evidence": {}})

    assert isinstance(verilays.langgraph.summary_node({})["messages"][0], HumanMessage)
    assert verilays.langgraph.summary_node({}) == {}
