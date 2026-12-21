"""Tests for passive source health (:mod:`dashboard.health`) and ``/api/v1/health``.

Runnable under pytest or directly (``python tests/test_health.py``).
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from dashboard import create_app  # noqa: E402
from dashboard.config import CalendarConfig, Settings  # noqa: E402
from dashboard.data import default_source  # noqa: E402
from dashboard.data.chmi_daily import ChmiDailyForecastSource  # noqa: E402
from dashboard.data.ical import IcalCalendarSource  # noqa: E402
from dashboard.health import HealthRegistry, SourceHealth  # noqa: E402

SECRET_URL = "https://calendar.example/secret-token-abc123/basic.ics"


class _ExplodingSource:
    """A data source that fails the test if anything asks it for data."""

    def fetch(self, now):
        raise AssertionError("health probe must not fetch dashboard data")


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.content = b""

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    """A ``requests.Session`` stand-in: fails while ``down``, else returns ``payload``."""

    def __init__(self, payload: dict | None = None) -> None:
        self.down = False
        self._payload = payload or {}

    def get(self, url, **kwargs):
        if self.down:
            raise requests.ConnectionError(f"cannot reach {url}")
        return _FakeResponse(self._payload)


def _app():
    return create_app(Settings(), source=_ExplodingSource())


def test_health_without_sources_is_ok_and_does_not_fetch():
    resp = _app().test_client().get("/api/v1/health")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok", "sources": {}}


def test_health_is_503_when_any_source_failed():
    app = _app()
    registry = app.extensions["health"]
    registry.tracker("good").ok()
    registry.tracker("bad").failed(requests.Timeout("slow"))
    registry.tracker("pending")

    resp = app.test_client().get("/api/v1/health")
    assert resp.status_code == 503
    body = resp.get_json()
    assert body["status"] == "degraded"
    assert body["sources"]["good"]["state"] == "ok"
    assert body["sources"]["bad"]["state"] == "error"
    assert body["sources"]["bad"]["error"] == "Timeout"
    assert body["sources"]["bad"]["last_ok"] is None
    assert body["sources"]["pending"]["state"] == "pending"


def test_pending_sources_count_as_healthy():
    app = _app()
    app.extensions["health"].tracker("not-yet-fetched")
    assert app.test_client().get("/api/v1/health").status_code == 200


def test_recovery_clears_the_error_and_keeps_last_ok():
    tracker = SourceHealth("x")
    tracker.failed(RuntimeError("boom"))
    tracker.ok()
    status = tracker.status()
    assert status.state == "ok"
    assert status.error is None
    assert status.last_ok == status.last_attempt


def test_source_records_real_fetch_outcomes():
    tracker = SourceHealth("chmi_daily")
    source = ChmiDailyForecastSource(cache_ttl_s=0, health=tracker)
    session = _FakeSession({"data": []})
    source._session = session

    assert tracker.status().state == "pending"
    source.daily(datetime.now())
    assert tracker.status().state == "ok"

    session.down = True
    source.daily(datetime.now())
    status = tracker.status()
    assert status.state == "error"
    assert status.error == "ConnectionError"
    assert status.last_ok is not None


def test_ical_feed_errors_do_not_leak_the_url():
    tracker = SourceHealth("ical[0]")
    source = IcalCalendarSource(
        (CalendarConfig(url=SECRET_URL, label="P"),), cache_ttl_s=0, health=[tracker]
    )
    session = _FakeSession()
    session.down = True
    source._session = session

    source.events(datetime.now())
    json_status = str(tracker.status().to_json())
    assert tracker.status().state == "error"
    assert "secret-token" not in json_status


def test_default_source_registers_one_tracker_per_live_provider():
    settings = Settings(
        calendars=(
            CalendarConfig(url=SECRET_URL, label="P"),
            CalendarConfig(url=SECRET_URL + "?2", label="W"),
        )
    )
    registry = HealthRegistry()
    default_source(settings, registry)
    assert [s.name for s in registry.statuses()] == ["ical[0]", "ical[1]"]


def test_health_is_not_logged(caplog):
    client = _app().test_client()
    with caplog.at_level(logging.INFO):
        client.get("/api/v1/health")
        client.get("/api/v1/does-not-exist")
    messages = [r.getMessage() for r in caplog.records]
    assert not any("/api/v1/health" in m for m in messages)
    assert any("/api/v1/does-not-exist" in m for m in messages)


if __name__ == "__main__":
    test_health_without_sources_is_ok_and_does_not_fetch()
    test_health_is_503_when_any_source_failed()
    test_pending_sources_count_as_healthy()
    test_recovery_clears_the_error_and_keeps_last_ok()
    test_source_records_real_fetch_outcomes()
    test_ical_feed_errors_do_not_leak_the_url()
    test_default_source_registers_one_tracker_per_live_provider()
    print("ok")
