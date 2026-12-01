"""The real phone line: a LiveKit room with the callee dialled in over the SIP trunk."""
import asyncio
import logging

from livekit import api, rtc

log = logging.getLogger("verilays")

CALLEE = "callee"
MAX_CALL_SECONDS = 240
# Nothing heard from them this long after they answered means the call won't work: stop paying for it.
FIRST_WORDS_SECONDS = 60
# Time for the caller's goodbye to be heard before hanging up.
GOODBYE_SECONDS = 4


class PhoneLine:
    def __init__(self, settings, number, room, lkapi):
        self.settings = settings
        self.number = number
        self.room = room
        self.lkapi = lkapi
        self.left = asyncio.Event()
        self.answered_at = None

        @room.on("participant_disconnected")
        def _gone(participant):
            if participant.identity == CALLEE:
                self.left.set()

    async def dial(self):
        """Ring the number until it answers. None, or why it didn't connect."""
        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=self.settings.sip_trunk, sip_call_to=self.number, room_name=self.room.name,
            participant_identity=CALLEE, wait_until_answered=True)
        if self.settings.caller_id:
            request.sip_number = self.settings.caller_id
        try:
            await self.lkapi.sip.create_sip_participant(request)
            self.answered_at = asyncio.get_running_loop().time()
        except api.SipCallError as e:
            return f"didn't connect: {e.sip_status_code} {e.sip_status}"
        except api.TwirpError as e:
            return f"didn't connect: {e.message}"

    async def converse(self, session, caller):
        """Until the caller ends the call ("ended"), the other side hangs up ("ended"), time runs out, or
        nothing at all was heard from them in the first minute.
        """
        loop = asyncio.get_running_loop()
        answered_at = loop.time() if self.answered_at is None else self.answered_at
        stop_at = answered_at + MAX_CALL_SECONDS
        # Already heard while the caller was still opening, or heard from now on (a half sentence counts).
        heard = any(getattr(item, "role", None) == "user" for item in session.history.items)

        def on_heard(event):
            nonlocal heard
            heard = heard or bool(event.transcript.strip())

        session.on("user_input_transcribed", on_heard)
        while not self.left.is_set():
            if not heard and loop.time() > answered_at + FIRST_WORDS_SECONDS:
                return f"heard nothing from the other side in the first {FIRST_WORDS_SECONDS:g} seconds"
            if caller.notes.ended:
                await asyncio.sleep(GOODBYE_SECONDS)
                return "ended"
            if loop.time() > stop_at:
                return "timed out"
            await asyncio.sleep(0.5)
        return "ended"

    async def close(self):
        """Delete the room, which hangs up the phone."""
        try:
            await self.lkapi.room.delete_room(api.DeleteRoomRequest(room=self.room.name))
        except api.TwirpError as e:
            log.warning("couldn't delete room %s: %s", self.room.name, e.message)
