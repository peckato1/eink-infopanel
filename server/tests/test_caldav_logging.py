"""Tests for silencing caldav's iCal fix-up warning (:mod:`dashboard.data.caldav`).

Runnable under pytest or directly (``python tests/test_caldav_logging.py``).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from caldav.lib import vcal  # noqa: E402

import dashboard.data.caldav  # noqa: E402, F401 — installs the filter

# An event without DTSTAMP: caldav adds one and logs a diff of the event.
EVENT = (
    "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\nUID:x\n"
    "DTSTART:20261221T100000Z\nSUMMARY:Private appointment\n"
    "END:VEVENT\nEND:VCALENDAR\n"
)


def _logged(caplog, level: int) -> list[str]:
    caldav_logger = logging.getLogger("caldav")
    old = caldav_logger.level
    caldav_logger.setLevel(level)
    try:
        caplog.clear()
        with caplog.at_level(level):
            # The library only warns on power-of-two counts; reset so it does.
            vcal.fixup_error_loggings = 0
            assert "DTSTAMP" in vcal.fix(EVENT)
            logging.getLogger("caldav").warning("some other caldav warning")
        return [r.getMessage() for r in caplog.records if r.name == "caldav"]
    finally:
        caldav_logger.setLevel(old)


def test_fixup_warning_is_dropped_at_info(caplog):
    messages = _logged(caplog, logging.INFO)
    assert not any("Private appointment" in m for m in messages)
    assert messages == ["some other caldav warning"]


def test_fixup_warning_is_kept_at_debug(caplog):
    messages = _logged(caplog, logging.DEBUG)
    assert any("Private appointment" in m for m in messages)
