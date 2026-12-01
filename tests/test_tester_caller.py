"""The tester's caller against a scripted booking agent, in text: no phone, no speech, no real model."""
import asyncio
import datetime
import uuid
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("livekit.agents", reason="needs the tester extra: uv sync --extra tester")

from livekit.agents import AgentSession, llm  # noqa: E402
from livekit.agents.types import DEFAULT_API_CONNECT_OPTIONS  # noqa: E402

from tests.conftest import DSN  # noqa: E402
from tests.test_google_calendar import CALENDAR_ID, FakeCalendar  # noqa: E402
from verilays.systems import google_calendar  # noqa: E402
from verilays.tester.caller import OPENING, Caller  # noqa: E402
from verilays.tester import phone  # noqa: E402
from verilays.tester.notes import Notes  # noqa: E402
from verilays.tester.run import in_one_run, run_call, wait_for_verdicts  # noqa: E402

TZ = ZoneInfo("Asia/Jerusalem")
SLOT = datetime.datetime(2026, 12, 6, 10, 0, tzinfo=TZ)
EMAIL = "tests@example.com"


def tool(name, **arguments):
    import json
    return {"tool_calls": [llm.FunctionToolCall(name=name, arguments=json.dumps(arguments), call_id=uuid.uuid4().hex)]}


def says(text):
    return {"content": text}


class ScriptedModel(llm.LLM):
    """Plays the caller's model: each time it's asked, the next step of the script."""

    def __init__(self, *steps):
        super().__init__()
        self.steps = list(steps)

    def chat(self, *, chat_ctx, tools=None, conn_options=DEFAULT_API_CONNECT_OPTIONS, **kwargs):
        step = self.steps.pop(0) if self.steps else says("ok")
        return _Stream(step, self, chat_ctx=chat_ctx, tools=tools or [], conn_options=conn_options)


class _Stream(llm.LLMStream):
    def __init__(self, step, model, **kwargs):
        self.step = step
        super().__init__(model, **kwargs)

    async def _run(self):
        delta = llm.ChoiceDelta(role="assistant", **self.step)
        self._event_ch.send_nowait(llm.ChatChunk(id=uuid.uuid4().hex, delta=delta))


class Line:
    """A phone line that connects, and drops or breaks when told to."""

    def __init__(self, receptionist=(), fails=None, drops=False, breaks=False):
        self.breaks = breaks
        self.receptionist = list(receptionist)
        self.fails = fails
        self.drops = drops
        self.closed = False

    async def dial(self):
        if self.fails:
            return self.fails

    async def converse(self, session, caller):
        for line in self.receptionist:
            await session.run(user_input=line)
        if self.breaks:
            raise ConnectionError("the room went away")
        return "dropped" if self.drops else "ended"

    async def close(self):
        self.closed = True


BOOK_AND_CANCEL = [
    tool("booking_confirmed", date="2026-12-06", time="10:00"), says("Please cancel it."),
    tool("cancellation_confirmed"), says("Thanks."),
    tool("end_call"), says("Bye."),
]
RECEPTIONIST = ["You're booked for Sunday at 10.", "Cancelled.", "Anything else?"]
REQUEST = "I'd like to book Sunday at 10."


def call(model, line, language="en", **caller_options):
    caller = Caller(**{"slot": SLOT, "email": EMAIL, "language": language, **caller_options})

    # The model is asked once right after the opening line, before the other side says anything.
    model.steps.insert(0, says(REQUEST))

    async def go():
        async with AgentSession(llm=model) as session:
            await session.start(caller, record=False)
            outcome = await run_call(line, session, caller)
            history = [item.text_content for item in session.history.items if item.type == "message"]
        return outcome, history

    # Around the whole loop, as `tester run` does: the session's tasks inherit the run's id from it.
    with in_one_run() as run_id:
        outcome, history = asyncio.run(go())
    return caller, outcome, run_id, history


def actions(db):
    return db.execute('SELECT action_type, run_id, params, "check" FROM verilays_actions ORDER BY created_at').fetchall()


@pytest.mark.parametrize("language", ["en", "he"])
def test_the_call_opens_by_saying_it_is_a_recorded_test(db, language):
    _, _, _, history = call(ScriptedModel(), Line(), language)
    assert history[0] == OPENING[language]


def test_the_caller_is_told_that_passing_a_request_on_is_not_a_booking():
    instructions = Caller(slot=SLOT, email=EMAIL, language="he").instructions
    assert "booking_not_possible" in instructions and "Passing a request on is not a booking" in instructions


def test_when_they_cannot_book_the_call_ends_and_nothing_is_recorded(db):
    caller, outcome, _, _ = call(ScriptedModel(tool("booking_not_possible"), says("Bye.")), Line(["We'll call you back."]))
    assert (caller.notes.ended, caller.notes.refused, outcome) == (True, True, "completed")
    assert actions(db) == []


def test_the_caller_asks_for_the_booking_without_waiting_for_the_other_side(db):
    # Their greeting overlaps our opening and is thrown away, so waiting for them to speak means silence.
    _, _, _, history = call(ScriptedModel(), Line())
    assert history[:2] == [OPENING["en"], REQUEST]


def test_the_caller_asks_for_the_test_name_and_its_own_email():
    instructions = Caller(slot=SLOT, email=EMAIL, language="he").instructions
    assert "Test Caller" in instructions and EMAIL in instructions and "Hebrew" in instructions


@pytest.mark.parametrize("language", ["en", "he"])
def test_the_call_never_names_who_is_behind_it(language):
    heard = OPENING[language] + Caller(slot=SLOT, email=EMAIL, language=language).instructions
    assert "verilays" not in heard.lower()
    assert {"en": "automated test call", "he": "אוטומטית"}[language] in OPENING[language]


def test_a_confirmed_booking_and_cancellation_are_recorded_as_actions_of_one_run(db):
    line = Line(RECEPTIONIST)
    caller, outcome, run_id, _ = call(ScriptedModel(*BOOK_AND_CANCEL), line)

    rows = actions(db)
    assert outcome == "completed"
    assert [row["action_type"] for row in rows] == ["tester_booking", "tester_cancellation"]
    assert {row["run_id"] for row in rows} == {run_id}
    assert rows[0]["params"] == {"start": "2026-12-06 10:00:00+02:00", "attendee_email": EMAIL}
    assert (rows[0]["check"]["count_cancelled"], rows[1]["check"]["exists"]) == (True, False)
    assert (caller.notes.booked, caller.notes.cancelled, line.closed) == (SLOT, True, True)


def test_the_time_the_agent_confirmed_is_recorded_even_if_it_is_not_the_one_asked_for(db):
    call(ScriptedModel(tool("booking_confirmed", date="2026-12-06", time="11:00"), says("ok")), Line(["Booked, 11."]))
    assert actions(db)[0]["params"]["start"] == "2026-12-06 11:00:00+02:00"


def test_a_cancellation_with_nothing_booked_records_nothing(db):
    call(ScriptedModel(tool("cancellation_confirmed"), says("ok")), Line(["Cancelled."]))
    assert actions(db) == []


def test_a_date_that_is_not_a_date_records_nothing(db):
    call(ScriptedModel(tool("booking_confirmed", date="Sunday", time="10"), says("ok")), Line(["Booked."]))
    assert actions(db) == []


def test_a_call_that_does_not_connect_reports_why(db):
    line = Line(fails="didn't connect: 486 Busy Here")
    _, outcome, _, history = call(ScriptedModel(), line)
    assert (outcome, history, line.closed) == ("didn't connect: 486 Busy Here", [], True)


def test_a_call_that_drops_before_the_end_is_dropped(db):
    model = ScriptedModel(*BOOK_AND_CANCEL[:2])
    caller, outcome, _, _ = call(model, Line(RECEPTIONIST[:1], drops=True))
    assert (outcome, caller.notes.booked, caller.notes.cancelled) == ("dropped", SLOT, False)


def test_the_agent_hanging_up_after_the_cancellation_is_not_a_drop(db):
    _, outcome, _, _ = call(ScriptedModel(*BOOK_AND_CANCEL[:4]), Line(RECEPTIONIST[:2], drops=True))
    assert outcome == "completed"


def test_the_run_verifies_the_booking_then_the_cancellation(db, monkeypatch):
    events = [{"id": "e1", "status": "confirmed", "start": {"dateTime": SLOT.isoformat()},
               "end": {"dateTime": (SLOT + datetime.timedelta(minutes=30)).isoformat()},
               "attendees": [{"email": EMAIL}]}]
    monkeypatch.setattr(google_calendar, "_service", lambda: FakeCalendar(events))
    monkeypatch.setenv("VERILAYS_GOOGLE_CALENDAR", CALENDAR_ID)
    _, _, run_id, _ = call(ScriptedModel(*BOOK_AND_CANCEL), Line(RECEPTIONIST))

    def cancel_arrives(seconds):
        events[0]["status"] = "cancelled"

    rows = wait_for_verdicts(DSN, run_id, sleep=cancel_arrives)

    assert [(row["action_type"], row["status"]) for row in rows] == [
        ("tester_booking", "verified"), ("tester_cancellation", "verified")]


def test_a_call_that_breaks_midway_reports_it_and_keeps_what_was_noted(db):
    line = Line(RECEPTIONIST[:1], breaks=True)
    caller, outcome, _, _ = call(ScriptedModel(*BOOK_AND_CANCEL[:2]), line)
    assert outcome.startswith("failed: ConnectionError")
    assert (caller.notes.booked, line.closed) == (SLOT, True)


def test_a_confirmed_time_that_already_had_an_invite_records_nothing(db):
    caller, _, _, _ = call(ScriptedModel(*BOOK_AND_CANCEL), Line(RECEPTIONIST),
                           slot=SLOT + datetime.timedelta(days=1), taken={SLOT})

    assert actions(db) == []
    assert (caller.notes.already_there, caller.notes.booked, caller.notes.cancelled) == (True, SLOT, True)


class SilentRoom:
    def on(self, event):
        return lambda callback: callback


class HeardSession:
    """Stands in for the AgentSession: says the other side was heard after `after` seconds, or never."""

    def __init__(self, after=None, already=False):
        self.after = after
        items = [llm.ChatMessage(role="user", content=["shalom"])] if already else []
        self.history = llm.ChatContext(items)

    def on(self, event, callback):
        if event == "user_input_transcribed" and self.after is not None:
            transcript = type("Heard", (), {"transcript": "shalom"})()
            asyncio.get_running_loop().call_later(self.after, callback, transcript)


def converse(session, ends_after, monkeypatch):
    monkeypatch.setattr(phone, "FIRST_WORDS_SECONDS", 0.6)

    async def go():
        line = phone.PhoneLine(None, "+97230000000", SilentRoom(), None)
        caller = type("C", (), {"notes": Notes()})()
        asyncio.get_running_loop().call_later(ends_after, setattr, caller.notes, "ended", True)
        monkeypatch.setattr(phone, "GOODBYE_SECONDS", 0)
        return await line.converse(session, caller)

    return asyncio.run(go())


def test_a_call_where_nothing_is_heard_is_cut_short(monkeypatch):
    assert converse(HeardSession(), ends_after=30, monkeypatch=monkeypatch).startswith("heard nothing")


@pytest.mark.parametrize("session", [HeardSession(after=0.1), HeardSession(already=True)],
                         ids=["heard during the call", "heard during the opening"])
def test_a_call_where_they_were_heard_goes_on_past_the_first_minute(session, monkeypatch):
    assert converse(session, ends_after=1.5, monkeypatch=monkeypatch) == "ended"
