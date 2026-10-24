"""Tests for :func:`dashboard.localzone.local_zone`.

Runnable either under pytest or directly (``python tests/test_localzone.py``),
so no extra test dependency is required.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dashboard.localzone import local_zone  # noqa: E402


def _zone_for(tz: str):
    old = os.environ.get("TZ")
    os.environ["TZ"] = tz
    local_zone.cache_clear()
    try:
        return local_zone()
    finally:
        if old is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = old
        local_zone.cache_clear()


def test_zone_follows_dst_rules():
    """Unlike ``astimezone().tzinfo``, the offset changes across the switch."""
    zone = _zone_for("Europe/Prague")
    assert zone.utcoffset(datetime(2026, 10, 24, 12)) == timedelta(hours=2)
    assert zone.utcoffset(datetime(2026, 10, 26, 12)) == timedelta(hours=1)


def test_unknown_tz_falls_back_to_fixed_offset():
    zone = _zone_for("Nowhere/Atlantis")
    assert zone.utcoffset(datetime.now()) is not None


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} passed")
