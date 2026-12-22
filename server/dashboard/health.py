"""Passive health tracking for the live data sources.

Every live source already contacts its upstream on its own schedule (whenever its cache expires during a render) and, on failure, quietly serves a stale copy or a fallback.
That keeps the panel up, but hides outages.
Each source therefore reports the outcome of every real fetch attempt to a :class:`SourceHealth`, and the ``/api/v1/health`` endpoint just reads them back: no extra upstream traffic, and no latency, however often an uptime monitor polls.

The flip side is that an outage shows up only after the next real fetch attempt, i.e. at the next panel refresh.

Errors are exposed by exception type only: messages from ``requests`` carry the URL, and ICS feed URLs are secrets.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

#: How long a source may keep failing before it counts as an outage. Until then
#: the panel shows a stale copy that is still good enough.
FAILURE_TOLERANCE_S = 3 * 3600


@dataclass(frozen=True)
class SourceStatus:
    """A snapshot of one source's last fetch attempt."""

    name: str
    #: ``"ok"``, ``"error"``, or ``"pending"`` (not attempted since start).
    state: str
    last_attempt: float | None
    last_ok: float | None
    error: str | None
    #: First failure of the current unbroken run of failures.
    failing_since: float | None = None

    @property
    def outage(self) -> bool:
        """Whether the source is down for long enough to raise an alarm.

        A source with no successful fetch since start has no stale copy to show, so its first failure counts.
        Otherwise the run of failures must span the tolerance, measured from its first to its latest failed attempt, not from the last success or up to now: nothing is fetched during quiet hours, so a single failure next to them must not look like a long outage.
        """
        if self.state != "error":
            return False
        if self.last_ok is None:
            return True
        return self.last_attempt - self.failing_since >= FAILURE_TOLERANCE_S

    def to_json(self) -> dict:
        return {
            "state": self.state,
            "last_attempt": _iso(self.last_attempt),
            "last_ok": _iso(self.last_ok),
            "error": self.error,
            "failing_since": _iso(self.failing_since),
        }


class SourceHealth:
    """Records the outcome of one source's fetch attempts. Thread-safe."""

    def __init__(self, name: str) -> None:
        self.name = name
        self._lock = threading.Lock()
        self._last_attempt: float | None = None
        self._last_ok: float | None = None
        self._error: str | None = None
        self._failing_since: float | None = None

    def ok(self) -> None:
        now = time.time()
        with self._lock:
            self._last_attempt = self._last_ok = now
            self._error = None
            self._failing_since = None

    def failed(self, exc: BaseException) -> None:
        with self._lock:
            self._last_attempt = time.time()
            if self._failing_since is None:
                self._failing_since = self._last_attempt
            self._error = type(exc).__name__

    def status(self) -> SourceStatus:
        with self._lock:
            if self._last_attempt is None:
                state = "pending"
            else:
                state = "error" if self._error else "ok"
            return SourceStatus(
                name=self.name,
                state=state,
                last_attempt=self._last_attempt,
                last_ok=self._last_ok,
                error=self._error,
                failing_since=self._failing_since,
            )


class HealthRegistry:
    """The set of tracked sources, as reported by the health endpoint."""

    def __init__(self) -> None:
        self._sources: list[SourceHealth] = []

    def tracker(self, name: str) -> SourceHealth:
        """Create and register a tracker for one source."""
        tracker = SourceHealth(name)
        self._sources.append(tracker)
        return tracker

    def statuses(self) -> list[SourceStatus]:
        return [s.status() for s in self._sources]


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts))
