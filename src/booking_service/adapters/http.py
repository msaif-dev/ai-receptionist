"""HTTP calls to vendors with a timeout and limited retries with backoff (NFR-09).

Idempotent requests (GET, PUT, DELETE, and POSTs the vendor deduplicates) are retried on
timeouts and 5xx. Non-idempotent POSTs (for example "send this SMS") are retried only when
the request certainly never reached the vendor (connection refused or connect timeout, or
HTTP 429). An ambiguous failure, such as a read timeout after the request was sent, raises
AmbiguousError instead of risking a duplicate (NFR-08).
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from booking_service.settings import get_settings

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
SAFE_RETRY_STATUS = {429}  # vendor did not process the request


class ExternalError(RuntimeError):
    """A vendor call failed after retries."""


class AmbiguousError(ExternalError):
    """The request may or may not have been processed; do not retry automatically."""


def request(method: str, url: str, *, retries: int | None = None, timeout: float | None = None,
            idempotent: bool = True, **kwargs: Any) -> httpx.Response:
    s = get_settings()
    retries = s.external_retries if retries is None else retries
    timeout = s.external_timeout_s if timeout is None else timeout
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = httpx.request(method, url, timeout=timeout, **kwargs)
            retryable = RETRY_STATUS if idempotent else SAFE_RETRY_STATUS
            if resp.status_code in retryable and attempt < retries:
                last = ExternalError(f"{method} {url} -> HTTP {resp.status_code}")
            else:
                if resp.status_code >= 400:
                    if not idempotent and resp.status_code in (502, 504):
                        raise AmbiguousError(f"{method} {url} -> HTTP {resp.status_code} (may have been processed)")
                    raise ExternalError(f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:300]}")
                return resp
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last = exc  # never reached the vendor: always safe to retry
            if attempt >= retries:
                break
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if not idempotent:
                raise AmbiguousError(f"{method} {url}: {type(exc).__name__} after sending; not retried") from exc
            last = exc
            if attempt >= retries:
                break
        time.sleep(min(0.25 * (2**attempt), 2.0))
    raise ExternalError(f"{method} {url} failed after {retries + 1} attempts: {last}")
