"""Tests for CHMI fetching and its retries (:mod:`dashboard.data.chmi_http`).

A real local server closes connections without a response, as CHMI was seen doing.
"""

from __future__ import annotations

import logging
import sys
import threading
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
import requests  # noqa: E402

from dashboard import create_app  # noqa: E402
from dashboard.config import ChmiConfig, Settings  # noqa: E402
from dashboard.data import PlaceholderSource, chmi, chmi_http  # noqa: E402


@contextmanager
def _server(outcomes):
    """Serve one outcome per request: ``None`` closes the connection, an int is a status."""
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            outcome = outcomes[len(hits)]
            hits.append(self.path)
            if outcome is None:
                self.close_connection = True
                return
            body = b'{"data": []}'
            self.send_response(outcome)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", hits
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(autouse=True)
def _no_delays(monkeypatch):
    monkeypatch.setattr(chmi_http, "_RETRY_DELAYS_S", (0, 0))


def test_closed_connection_is_retried_and_logged(caplog):
    with _server([None, 200]) as (url, hits), caplog.at_level(logging.WARNING):
        assert chmi_http.get_json(url) == {"data": []}
    assert len(hits) == 2
    messages = [r.getMessage() for r in caplog.records]
    assert any("attempt 1/3 failed" in m and "ConnectionError" in m for m in messages)
    assert any("attempt 2/3 succeeded" in m for m in messages)


def test_gives_up_after_three_attempts():
    with _server([None] * 3) as (url, hits), pytest.raises(requests.ConnectionError):
        chmi_http.get_json(url)
    assert len(hits) == 3


def test_http_error_is_not_retried():
    with _server([500]) as (url, hits), pytest.raises(requests.HTTPError):
        chmi_http.get_json(url)
    assert len(hits) == 1


def test_slow_failure_is_not_retried(monkeypatch):
    monkeypatch.setattr(chmi_http, "_RETRY_BUDGET_S", 0)
    with _server([None]) as (url, hits), pytest.raises(requests.ConnectionError):
        chmi_http.get_json(url)
    assert len(hits) == 1


def test_meteogram_survives_closed_connections_and_health_stays_200(monkeypatch):
    app = create_app(Settings(), source=PlaceholderSource())
    tracker = app.extensions["health"].tracker("chmi_meteogram")
    source = chmi.ChmiWeatherSource(
        ChmiConfig(station_id=204, cache_ttl_s=0), PlaceholderSource(), health=tracker
    )
    # First render: one closed connection, then fine. Second: all attempts fail.
    with _server([None, 200, None, None, None]) as (url, hits):
        monkeypatch.setattr(chmi, "_BASE_URL", url)
        source.weather(datetime.now())
        assert tracker.status().state == "ok"
        source.weather(datetime.now())
    assert len(hits) == 5
    assert tracker.status().state == "error"
    assert app.test_client().get("/api/v1/health").status_code == 200
