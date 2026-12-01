"""The test caller: a LiveKit agent that books one visit, asks to cancel it, and notes what it is told."""
import asyncio
import datetime
import logging

from livekit.agents import Agent, ToolError, function_tool

from verilays.tester import notes as recording
from verilays.tester.slot import TIMEZONE

log = logging.getLogger("verilays")

# The call says what it is, not who is behind it.
OPENING = {
    "en": "Hi, this is an automated test call. The call is recorded.",
    "he": "שלום, זו שיחת בדיקה אוטומטית. השיחה מוקלטת.",
}
LANGUAGES = {"en": "English", "he": "Hebrew"}
NAME = "Test Caller"


class Caller(Agent):
    def __init__(self, *, slot: datetime.datetime, email: str, language: str, taken=frozenset()):
        """taken: times that already had an invite to this email before the call."""
        self.slot = slot
        self.taken = taken
        self.email = email
        self.language = language
        self.notes = recording.Notes()
        super().__init__(instructions=(
            f"You are an automated test caller, phoning a business's booking line. Speak {LANGUAGES[language]}. "
            "MOST IMPORTANT RULE: only a booking made now, on this call, counts. The moment they say they can't "
            "check or book times themselves, or that someone will get back to you, or offer to take your details "
            "for their team, your whole reply is to call booking_not_possible. Passing a request on is not a "
            "booking: don't give details for it and don't ask again. "
            "You have already said that this is an automated, recorded test call. You are the customer; "
            "the other side takes the booking. "
            f"Book one visit on {slot:%A, %d %B %Y} at {slot:%H:%M}. "
            f"Your name is {NAME}. Your email is {email}: give it when asked, or offer it for the confirmation, "
            "and spell it if asked. If that time is not free, take the closest time they offer. "
            "Once they say it is booked, call booking_confirmed with the date and time THEY confirmed, "
            "then ask them to cancel that booking. "
            "Once they say it is cancelled, call cancellation_confirmed. "
            "Then say goodbye in a few words and call end_call. "
            "Keep every reply to one or two short sentences. Never claim to be a real customer or a person. "
            "Don't name any company you call for; if asked who you are, say this is an automated test call."
        ))

    async def greet(self, session):
        await session.say(OPENING[self.language], allow_interruptions=False)
        # Whatever they say over the opening isn't heard, so don't wait for them to speak first.
        await session.generate_reply(instructions="Now ask for the booking, in one short sentence.",
                                     tool_choice="none")

    @function_tool
    async def booking_confirmed(self, date: str, time: str) -> str:
        """Note that the other side said the visit is booked.

        Args:
            date: The day they confirmed, as YYYY-MM-DD.
            time: The start time they confirmed, as HH:MM in 24-hour time.
        """
        try:
            start = datetime.datetime.combine(
                datetime.date.fromisoformat(date), datetime.time.fromisoformat(time), tzinfo=TIMEZONE)
        except ValueError:
            raise ToolError(f"use date YYYY-MM-DD and time HH:MM, got {date!r} {time!r}") from None
        self.notes.booked = start
        self.notes.already_there = start in self.taken
        if not self.notes.already_there:
            await asyncio.to_thread(recording.record_booking, start, self.email)
        return "Noted. Now ask them to cancel this booking."

    @function_tool
    async def cancellation_confirmed(self) -> str:
        """Note that the other side said the booking is cancelled."""
        if self.notes.booked is None:
            raise ToolError("no booking was noted, so there is nothing to cancel")
        self.notes.cancelled = True
        if not self.notes.already_there:
            await asyncio.to_thread(recording.record_cancellation, self.notes.booked, self.email)
        return "Noted. Say goodbye and call end_call."

    @function_tool
    async def booking_not_possible(self) -> str:
        """Call this as soon as they say they can't book it on this call: they will pass your details on,
        call you back, or can't see free times. It ends the call.
        """
        self.notes.refused = True
        self.notes.ended = True
        return "The call is ending. Say a short goodbye."

    @function_tool
    async def end_call(self) -> str:
        """Hang up. Say goodbye first."""
        self.notes.ended = True
        return "The call is ending."
