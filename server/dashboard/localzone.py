"""The system's local timezone, with its DST rules.

``datetime.now().astimezone().tzinfo`` is only a fixed UTC offset — the one in force right now — so anything converted with it past the next DST switch comes out an hour off.
:func:`local_zone` returns the real zone instead, so wall-clock times stay right across the switch.
"""

from __future__ import annotations

import os
from datetime import datetime, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_LOCALTIME = "/etc/localtime"


@cache
def local_zone() -> tzinfo:
    """Return the system local zone (``$TZ``, else ``/etc/localtime``).

    Cached so every caller shares one instance — same-zone datetime arithmetic is then plain wall-clock arithmetic.
    Falls back to the current fixed offset when no zone data is available.
    """
    name = os.environ.get("TZ", "").lstrip(":")
    try:
        if name:
            return ZoneInfo(name)
        with open(_LOCALTIME, "rb") as f:
            return ZoneInfo.from_file(f, key="localtime")
    except (OSError, ValueError, ZoneInfoNotFoundError):
        return datetime.now().astimezone().tzinfo
