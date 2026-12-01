"""What the caller records while it talks. A claim about the calendar is a Verilays action, recorded with the
same decorator a user puts on a tool; the worker then reads the test calendar.
"""
import datetime
from dataclasses import dataclass

import verilays

FIELDS = ["start", "attendee_email"]
# How long the invite, or the cancellation, may take to reach the test calendar.
DEADLINE = "3m"


@dataclass
class Notes:
    booked: datetime.datetime | None = None
    cancelled: bool = False
    ended: bool = False  # the caller finished its scenario and said goodbye
    refused: bool = False  # they said they can't book on this call
    already_there: bool = False  # the confirmed time had an invite before the call, so it proves nothing


# count_cancelled: the caller cancels right after booking, so the event may be cancelled by the time it's read.
@verilays.action.google_calendar("tester_booking", fields_to_compare=FIELDS, count_cancelled=True, deadline=DEADLINE)
def record_booking(start, attendee_email):
    return {}


@verilays.action.google_calendar("tester_cancellation", fields_to_compare=FIELDS, exists=False, deadline=DEADLINE)
def record_cancellation(start, attendee_email):
    return {}
