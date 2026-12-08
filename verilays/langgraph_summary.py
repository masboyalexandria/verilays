"""The Verilays note added before each model call in a LangGraph agent. Needs verilays[langgraph]."""
import logging
from typing import Annotated, NotRequired

from langchain.agents.middleware import AgentMiddleware, AgentState
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import Command

import verilays

log = logging.getLogger(__name__)


def _add_outcomes(old, new):
    """Each tool call's outcomes are added to the run's; an empty list empties it, once the note is sent."""
    if not new:
        return []
    return (old or []) + new


class _State(AgentState):
    # The run's check_now outcomes not yet sent to the model. The state is per run, so runs never mix.
    verilays_checks: NotRequired[Annotated[list, _add_outcomes]]


def _with_outcomes(tool_message, outcomes):
    """The tool's message, plus its outcomes for the state. A tool that returned a Command passes unchanged."""
    if not outcomes or not isinstance(tool_message, ToolMessage):
        return tool_message
    return Command(update={"messages": [tool_message], "verilays_checks": outcomes})


def _note_update(state):
    """The note for the outcomes in the state, and the state's list emptied. Never raises: a failure adds nothing."""
    outcomes = state.get("verilays_checks")
    if not outcomes:
        return None
    try:
        note = verilays.summary(outcomes)
    except Exception as e:
        log.warning("Verilays note not added: %r", e)
        note = None
    if note is None:
        return {"verilays_checks": []}
    return {"messages": [HumanMessage(note)], "verilays_checks": []}


class Summary(AgentMiddleware):
    """create_agent(..., middleware=[verilays.langgraph.Summary()]): check_now tools report to the model.

    Around each tool call it gives the tool a list for its check_now outcome, and keeps the outcome in the
    run's state. Before each model call it adds them as one note.
    """
    state_schema = _State

    def wrap_tool_call(self, request, handler):
        token = verilays._checks.set([])
        try:
            tool_message = handler(request)
            outcomes = verilays._checks.get()
        finally:
            verilays._checks.reset(token)
        return _with_outcomes(tool_message, outcomes)

    async def awrap_tool_call(self, request, handler):
        token = verilays._checks.set([])
        try:
            tool_message = await handler(request)
            outcomes = verilays._checks.get()
        finally:
            verilays._checks.reset(token)
        return _with_outcomes(tool_message, outcomes)

    def before_model(self, state, runtime):
        return _note_update(state)

    async def abefore_model(self, state, runtime):
        return _note_update(state)


def summary_node(state):
    """For a hand-built graph, a node between the tools and the model: tools → verilays → agent.

    Call verilays.start_run() before graph.invoke, so the tools have a list to add to.
    """
    try:
        note = verilays.summary()
    except Exception as e:
        log.warning("Verilays note not added: %r", e)
        return {}
    if note is None:
        return {}
    return {"messages": [HumanMessage(note)]}
