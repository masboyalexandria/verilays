import datetime
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Jerusalem")
# Friday and Saturday: many businesses in Israel are closed.
WEEKEND = {4, 5}


def test_slot(today: datetime.date, taken=frozenset()) -> datetime.datetime:
    """10:00 on the first working day at least 3 days after `today` whose 10:00 isn't in `taken`."""
    day = today + datetime.timedelta(days=3)
    while True:
        slot = datetime.datetime.combine(day, datetime.time(10), tzinfo=TIMEZONE)
        if day.weekday() not in WEEKEND and slot not in taken:
            return slot
        day += datetime.timedelta(days=1)


test_slot.__test__ = False  # not a pytest test, despite its name
