"""Reading over the network, with a few retries when the other side is briefly unavailable."""

import logging
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

log = logging.getLogger("bellhaven")

BUSY = {429, 502, 503, 504}
WAITS = (0.5, 1, 2)  # seconds before each retry
LONGEST_WAIT = 30


def _asked_to_wait(response: httpx.Response) -> float | None:
    """The Retry-After header, which is either seconds or a date."""
    value = response.headers.get("retry-after", "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except ValueError:
        return None
    return max(0.0, (when.astimezone(UTC) - datetime.now(UTC)).total_seconds())


def get(client: httpx.Client, path: str, **kwargs) -> httpx.Response:
    """GET, trying again after a dropped connection or a busy reply. Only for reads: a write must never be repeated blindly."""
    for wait in (*WAITS, None):
        try:
            response = client.get(path, **kwargs)
        except httpx.TransportError as error:
            if wait is None:
                raise
            reason = type(error).__name__
        else:
            if wait is None or response.status_code not in BUSY:
                return response
            asked = _asked_to_wait(response)
            if asked is not None and asked > LONGEST_WAIT:
                return response  # told to stay away for longer than a daily job should hang
            wait, reason = max(wait, asked or 0), str(response.status_code)
        log.warning("Read failed (%s). Trying again in %.1f seconds.", reason, wait)
        time.sleep(wait)
    raise AssertionError("unreachable")
