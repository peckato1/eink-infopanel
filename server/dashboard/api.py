"""HTTP API — the endpoints the firmware and developers talk to.

Kept deliberately thin: each route delegates to the :class:`DashboardService` registered on the app.
"""

from __future__ import annotations

import io
import json

from flask import Blueprint, Response, current_app, jsonify, request

from .health import HealthRegistry
from .service import DashboardService
from .telemetry import TelemetrySink

bp = Blueprint("api", __name__, url_prefix="/api/v1")


def _service() -> DashboardService:
    return current_app.extensions["dashboard"]


def _health() -> HealthRegistry:
    return current_app.extensions["health"]


def _telemetry() -> TelemetrySink:
    return current_app.extensions["telemetry"]


@bp.get("/image.bin")
def image_bin() -> Response:
    """Packed frame for the firmware, with the next wake-up hint."""
    vbat = request.args.get("vbat", type=float)
    frame = _service().build_frame(vbat=vbat)
    return Response(
        frame.payload,
        status=200,
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(frame.payload)),
            "X-Next-Wakeup": str(frame.next_wakeup),
        },
    )


@bp.get("/preview")
def preview() -> Response:
    """Human-friendly PNG of the current design, for development."""
    vbat = request.args.get("vbat", type=float)
    image = _service().render_image(vbat=vbat)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    buf.seek(0)
    return Response(buf, status=200, headers={"Content-Type": "image/png"})


@bp.get("/health")
def health() -> Response:
    """Health for uptime monitors: the last fetch outcome of every live source.

    Reads what the sources recorded during real renders — it neither fetches nor renders, so it answers instantly.
    503 when any source has an outage: it kept failing for ``FAILURE_TOLERANCE_S``, or has not succeeded once since start. A shorter failure only shows in that source's ``state``; sources not yet attempted count as healthy.
    """
    statuses = _health().statuses()
    healthy = not any(s.outage for s in statuses)
    body = {
        "status": "ok" if healthy else "degraded",
        "sources": {s.name: s.to_json() for s in statuses},
    }
    return Response(
        json.dumps(body),
        status=200 if healthy else 503,
        content_type="application/json",
    )


@bp.post("/telemetry")
def telemetry() -> Response:
    """Best-effort device telemetry sink (RSSI, heap, battery, …).

    Forwarded to VictoriaMetrics when configured; always logged.
    """
    body = request.get_json(silent=True) or {}
    _telemetry().record(body)
    return jsonify(ok=True)
