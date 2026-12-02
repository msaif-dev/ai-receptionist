"""HTTP calls to vendors with a timeout and limited retries with backoff (NFR-09)."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from booking_service.settings import get_settings

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class ExternalError(RuntimeError):
    """A vendor call failed after retries."""


def request(method: str, url: str, *, retries: int | None = None, timeout: float | None = None,
            **kwargs: Any) -> httpx.Response:
    s = get_settings()
    retries = s.external_retries if retries is None else retries
    timeout = s.external_timeout_s if timeout is None else timeout
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = httpx.request(method, url, timeout=timeout, **kwargs)
            if resp.status_code in RETRY_STATUS and attempt < retries:
                last = ExternalError(f"{method} {url} -> HTTP {resp.status_code}")
            else:
                if resp.status_code >= 400:
                    raise ExternalError(f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:300]}")
                return resp
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last = exc
            if attempt >= retries:
                break
        time.sleep(min(0.25 * (2**attempt), 2.0))
    raise ExternalError(f"{method} {url} failed after {retries + 1} attempts: {last}")
