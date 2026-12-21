"""Live calendar source backed by iCalendar (ICS) feeds.

Fetches one or more ICS URLs, expands recurring events over a forward window, and maps them to :class:`~dashboard.models.CalendarEvent`.
Raw feeds are cached with a short TTL so repeated renders don't hammer the network.
A fetch failure falls back to the last good copy (or is skipped) rather than taking the whole dashboard down.
"""

from __future__ import annotations

import logging
import time as _time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta

import icalendar
import recurring_ical_events
import requests

from ..config import CalendarConfig
from ..health import SourceHealth
from ..localzone import local_zone
from ..models import CalendarEvent

log = logging.getLogger(__name__)

_FETCH_TIMEOUT_S = 10
_USER_AGENT = "esp-epaper-dashboard/1.0 (+ical)"


def expand_ics(
    raw: bytes | str,
    label: str,
    start: datetime,
    end: datetime,
    tz,
) -> list[CalendarEvent]:
    """Parse ICS data and map events in ``[start, end)`` to calendar events.

    Recurrences are expanded over the window.
    ``start``/``end`` must be timezone-aware; ``tz`` is the local zone timed events are rendered in.
    Shared by the ICS-feed and CalDAV sources.
    """
    cal = icalendar.Calendar.from_ical(raw)
    out: list[CalendarEvent] = []
    for comp in recurring_ical_events.of(cal).between(start, end):
        title = str(comp.get("SUMMARY", "")).strip()
        if not title:
            continue
        out.extend(_occurrence_events(comp, title, label, start, end, tz))
    return out


def _occurrence_events(
    comp,
    title: str,
    label: str,
    start: datetime,
    end: datetime,
    tz,
) -> list[CalendarEvent]:
    """Map one expanded occurrence to one event per day it covers.

    A multi-day entry (a holiday, a trip) has to appear on every day it runs,
    not just its first, and one that began before the window still shows on
    the days it reaches into. Days after the first are emitted as all-day rows:
    the event occupies the whole of them, so repeating its start time would lie.
    """
    dt = comp["DTSTART"].dt
    if isinstance(dt, datetime):
        if dt.tzinfo is not None:
            dt = dt.astimezone(tz)
        first_day, head_time, head_all_day = dt.date(), dt.strftime("%H:%M"), False
    else:  # a plain date → all-day event
        first_day, head_time, head_all_day = dt, "", True
    last_day = max(first_day, _last_day(comp, first_day, tz))

    # Clip to the window; ``end`` is exclusive, so its own day only counts
    # when the window ends past midnight.
    first_day = max(first_day, start.date())
    last_day = min(last_day, (end - timedelta(seconds=1)).date())

    events: list[CalendarEvent] = []
    day = first_day
    while day <= last_day:
        head = day == first_day
        events.append(
            CalendarEvent(
                date=day,
                time=head_time if head else "",
                title=title,
                all_day=head_all_day or not head,
                calendar=label,
            )
        )
        day += timedelta(days=1)
    return events


def _last_day(comp, first_day: date, tz) -> date:
    """Return the last day an occurrence covers (inclusive).

    ``DTEND`` is exclusive in both forms: an all-day event ends on the date
    after its final day, and a timed one ending at midnight belongs to the
    previous day.
    """
    dtend = comp.get("DTEND")
    if dtend is None:
        return first_day
    dt = dtend.dt
    if not isinstance(dt, datetime):
        return dt - timedelta(days=1)
    if dt.tzinfo is not None:
        dt = dt.astimezone(tz)
    return dt.date() - timedelta(days=1) if dt.time() == time.min else dt.date()


class IcalCalendarSource:
    """A :class:`~dashboard.data.CalendarSource` over a set of ICS feeds."""

    def __init__(
        self,
        calendars: tuple[CalendarConfig, ...],
        *,
        window_days: int = 7,
        cache_ttl_s: int = 900,
        health: list[SourceHealth] | None = None,
    ) -> None:
        """``health`` holds one tracker per feed, in ``calendars`` order."""
        self._calendars = calendars
        trackers = health or [SourceHealth(f"ical[{i}]") for i in range(len(calendars))]
        # Keyed by URL like the cache; feed URLs are secret, so trackers are named by index.
        self._health = {cal.url: t for cal, t in zip(calendars, trackers, strict=True)}
        self._window_days = window_days
        self._cache_ttl_s = cache_ttl_s
        # url -> (monotonic fetch time, raw ICS bytes)
        self._cache: dict[str, tuple[float, bytes]] = {}
        # Reused across feeds for connection keep-alive.
        self._session = requests.Session()

    def events(self, now: datetime) -> list[CalendarEvent]:
        tz = local_zone()
        start = datetime.combine(now.date(), time.min, tzinfo=tz)
        end = start + timedelta(days=self._window_days)

        def fetch(cal: CalendarConfig) -> list[CalendarEvent]:
            raw = self._raw(cal.url)
            if raw is None:
                return []
            try:
                return expand_ics(raw, cal.label, start, end, tz)
            except Exception:  # noqa: BLE001 — a bad feed must not break others
                log.exception("failed to parse calendar %s", cal.url)
                return []

        # Feeds are independent, so fetch them concurrently; order is preserved
        # so the merged list stays deterministic.
        events: list[CalendarEvent] = []
        if self._calendars:
            with ThreadPoolExecutor(max_workers=len(self._calendars)) as pool:
                for cal_events in pool.map(fetch, self._calendars):
                    events.extend(cal_events)
        return events

    def _raw(self, url: str) -> bytes | None:
        """Return the ICS bytes for ``url``, cached, or ``None`` on failure."""
        cached = self._cache.get(url)
        if cached is not None and _time.monotonic() - cached[0] < self._cache_ttl_s:
            return cached[1]

        try:
            resp = self._session.get(
                url,
                headers={"User-Agent": _USER_AGENT},
                timeout=_FETCH_TIMEOUT_S,
            )
            resp.raise_for_status()
            raw = resp.content
        except requests.RequestException as exc:
            self._health[url].failed(exc)
            if cached is not None:
                log.warning(
                    "calendar fetch failed for %s, using stale copy: %s", url, exc
                )
                return cached[1]
            log.warning("calendar fetch failed for %s: %s", url, exc)
            return None

        self._health[url].ok()
        self._cache[url] = (_time.monotonic(), raw)
        return raw
