"""HTTP access to the CHMI data provider, shared by the meteogram and daily sources.

The provider occasionally accepts a connection and closes it without a response, so quick connection failures are retried.
Every attempt uses a fresh session: fetches are about an hour apart, so keep-alive gains nothing, and no stale connection or cookie can carry a failure over to the next attempt.
"""

from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)

_TIMEOUT_S = 10
_USER_AGENT = "esp-epaper-dashboard/1.0 (+chmi)"

#: Pauses before the second and third attempt.
_RETRY_DELAYS_S = (0.5, 1.0)
#: Do not retry once this much time has passed: the panel is awake, on battery,
#: waiting for its frame. In practice this rules out retrying a full timeout.
_RETRY_BUDGET_S = 5.0

_RETRYABLE = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
)


def get_json(url: str) -> dict:
    """Fetch ``url`` as JSON, retrying quick connection failures.

    Raises the last error when all attempts fail. HTTP error statuses are not retried.
    """
    attempts = len(_RETRY_DELAYS_S) + 1
    start = time.monotonic()
    for attempt in range(1, attempts + 1):
        try:
            data = _get_once(url)
        except _RETRYABLE as exc:
            elapsed = time.monotonic() - start
            log.warning(
                "CHMI attempt %d/%d failed after %.1f s: %s: %s",
                attempt, attempts, elapsed, type(exc).__name__, exc,
            )
            if attempt == attempts or elapsed >= _RETRY_BUDGET_S:
                raise
            time.sleep(_RETRY_DELAYS_S[attempt - 1])
        else:
            if attempt > 1:
                log.warning("CHMI attempt %d/%d succeeded: %s", attempt, attempts, url)
            return data
    raise AssertionError("unreachable")


def _get_once(url: str) -> dict:
    with requests.Session() as session:
        resp = session.get(
            url, headers={"User-Agent": _USER_AGENT}, timeout=_TIMEOUT_S
        )
        resp.raise_for_status()
        return resp.json()
