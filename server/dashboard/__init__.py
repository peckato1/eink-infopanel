"""Dashboard server package.

Renders a weather + calendar dashboard to the exact byte format the ESP32
e-paper firmware expects, and serves it over HTTP.
"""

from __future__ import annotations

import logging

from flask import Flask, request

from . import api
from .config import Settings
from .data import DataSource, default_source
from .health import HealthRegistry
from .rendering import Renderer
from .service import DashboardService
from .telemetry import sink_for

__all__ = ["create_app"]


def create_app(
    settings: Settings | None = None,
    source: DataSource | None = None,
) -> Flask:
    """Application factory.

    Wires the data source, renderer and service together and registers the API blueprint.
    Pass ``settings``/``source`` to override the defaults (e.g. in tests or when a live data source is available).

    The log level defaults to ``INFO`` and can be raised (e.g. to ``DEBUG``, which traces which CalDAV calendars matched) via ``[logging] level`` in ``config.toml``.
    """
    settings = settings or Settings.load()

    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # A custom ``source`` registers no trackers, so health then reports none.
    health = HealthRegistry()
    source = source or default_source(settings, health)

    app = Flask(__name__)
    app.config["SETTINGS"] = settings
    app.extensions["dashboard"] = DashboardService(
        settings=settings,
        source=source,
        renderer=Renderer(settings),
    )
    app.extensions["telemetry"] = sink_for(settings.telemetry)
    app.extensions["health"] = health

    app.register_blueprint(api.bp)

    @app.after_request
    def _log_request(response):
        """Log one INFO line per handled request, transport-independent.

        Health probes are skipped: an uptime monitor would otherwise flood the log.
        """
        if request.endpoint == "api.health":
            return response
        app.logger.info("%s %s → %s", request.method, request.path, response.status_code)
        return response

    return app
