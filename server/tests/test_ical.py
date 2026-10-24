"""Tests for the ICS expansion shared by the ICS and CalDAV sources.

Runnable either under pytest or directly (``python tests/test_ical.py``),
so no extra test dependency is required.
"""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard.data.ical import expand_ics  # noqa: E402

TZ = ZoneInfo("Europe/Prague")
TODAY = date(2026, 8, 9)
START = datetime.combine(TODAY, time.min, tzinfo=TZ)
END = START + timedelta(days=7)


def _ics(*events: str) -> bytes:
    body = "".join(f"BEGIN:VEVENT\n{e}\nEND:VEVENT\n" for e in events)
    head = "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//test//\n"
    return f"{head}{body}END:VCALENDAR\n".encode()


def _expand(*events: str):
    return expand_ics(_ics(*events), "W", START, END, TZ)


def test_single_all_day():
    (event,) = _expand(
        "UID:1\nDTSTART;VALUE=DATE:20260810\nDTEND;VALUE=DATE:20260811\nSUMMARY:Svátek"
    )
    assert (event.date, event.all_day, event.time) == (date(2026, 8, 10), True, "")


def test_multi_day_all_day_covers_every_day():
    events = _expand(
        "UID:2\nDTSTART;VALUE=DATE:20260810\nDTEND;VALUE=DATE:20260813\nSUMMARY:Dovolená"
    )
    # DTEND is exclusive → 10th, 11th, 12th.
    assert [e.date for e in events] == [
        date(2026, 8, 10),
        date(2026, 8, 11),
        date(2026, 8, 12),
    ]
    assert all(e.all_day and e.title == "Dovolená" for e in events)


def test_ongoing_event_is_clipped_to_window():
    """One that started before today shows from today on, never in the past."""
    events = _expand(
        "UID:3\nDTSTART;VALUE=DATE:20260806\nDTEND;VALUE=DATE:20260811\nSUMMARY:Tábor"
    )
    assert [e.date for e in events] == [date(2026, 8, 9), date(2026, 8, 10)]


def test_event_running_past_the_window_is_clipped():
    events = _expand(
        "UID:4\nDTSTART;VALUE=DATE:20260814\nDTEND;VALUE=DATE:20260901\nSUMMARY:Výlet"
    )
    assert [e.date for e in events] == [date(2026, 8, 14), date(2026, 8, 15)]


def test_timed_event_keeps_its_time_and_spans_following_days():
    events = _expand(
        "UID:5\nDTSTART;TZID=Europe/Prague:20260810T180000\n"
        "DTEND;TZID=Europe/Prague:20260812T120000\nSUMMARY:Konference"
    )
    assert [(e.date, e.time, e.all_day) for e in events] == [
        (date(2026, 8, 10), "18:00", False),
        (date(2026, 8, 11), "", True),
        (date(2026, 8, 12), "", True),
    ]


def test_timed_event_ending_at_midnight_stays_on_one_day():
    events = _expand(
        "UID:6\nDTSTART;TZID=Europe/Prague:20260810T200000\n"
        "DTEND;TZID=Europe/Prague:20260811T000000\nSUMMARY:Večeře"
    )
    assert [(e.date, e.time) for e in events] == [(date(2026, 8, 10), "20:00")]


def test_recurring_event_expands_per_occurrence():
    events = _expand(
        "UID:7\nDTSTART;TZID=Europe/Prague:20260810T070000\n"
        "DTEND;TZID=Europe/Prague:20260810T073000\n"
        "RRULE:FREQ=DAILY;COUNT=3\nSUMMARY:Běh"
    )
    assert [(e.date, e.time) for e in events] == [
        (date(2026, 8, 10), "07:00"),
        (date(2026, 8, 11), "07:00"),
        (date(2026, 8, 12), "07:00"),
    ]


def test_event_after_dst_switch_keeps_wall_time():
    """A window spanning the CEST→CET switch renders each side in its own offset."""
    start = datetime.combine(date(2026, 10, 24), time.min, tzinfo=TZ)
    events = expand_ics(
        _ics("UID:9\nDTSTART:20261026T090000Z\nDTEND:20261026T093000Z\nSUMMARY:Porada"),
        "W",
        start,
        start + timedelta(days=7),
        TZ,
    )
    assert [(e.date, e.time) for e in events] == [(date(2026, 10, 26), "10:00")]


def test_untitled_event_is_skipped():
    assert _expand("UID:8\nDTSTART;VALUE=DATE:20260810\nSUMMARY: ") == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok {name}")
