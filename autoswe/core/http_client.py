"""Shared stdlib HTTP JSON client with retry and Retry-After handling."""
from __future__ import annotations

import json
import time
from email.utils import parsedate_to_datetime
from urllib import error as url_error
from urllib import request

from autoswe.core.logging_utils import get_debug_logger, log, mask_sensitive

dbg = get_debug_logger()


def parse_retry_after(
    value: str | None,
    *,
    min_sec: float = 1.0,
    max_sec: float = 300.0,
) -> float | None:
    """Parse a ``Retry-After`` header value into seconds to wait.

    Handles both the delta-seconds form (``Retry-After: 120``) and the
    HTTP-date form. Returns ``None`` when the value is absent or malformed,
    in which case the caller falls back to exponential backoff.
    """
    if value is None:
        return None
    value = value.strip()
    if not value:
        return None
    # Delta-seconds form.
    try:
        seconds = float(value)
        return min(max(min_sec, seconds), max_sec)
    except ValueError:
        pass
    # HTTP-date form.
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    try:
        delta = dt.timestamp() - time.time()
    except (AttributeError, OverflowError, ValueError):
        return None
    return min(max(min_sec, delta), max_sec)


def http_json_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    body=None,
    timeout: float = 30,
    max_retries: int = 3,
    opener=None,
    error_prefix: str = "HTTP",
    error_label: str | None = None,
    rate_limit_handler=None,
    on_response=None,
):
    """Perform an HTTP JSON request with bounded retries on 429/5xx.

    Args:
        method: HTTP method (``"GET"``, ``"POST"``, ``"PUT"``, ``"PATCH"``, ...).
        url: Full target URL.
        headers: Request headers mapping.
        body: Optional JSON-serializable payload. Encoded whenever
            ``body is not None`` (preserving empty ``{}`` / ``[]`` payloads).
        timeout: Per-request timeout in seconds.
        max_retries: Maximum number of attempts (must be >= 1).
        opener: Optional callable matching ``urllib.request.urlopen(req, timeout=...)``.
        error_prefix: Prefix for default ``RuntimeError`` messages.
        error_label: Optional full label overriding ``f"{error_prefix} {url}"``.
        rate_limit_handler: Optional ``(exc, content, attempt, max_retries) -> float | None``.
            If it returns a float wait duration, sleep and retry; if it returns
            ``None``, fall through to default retry/error handling. It may also
            raise directly for non-retryable errors.
        on_response: Optional callback invoked with the HTTP response object on 2xx.
    """
    label = error_label if error_label is not None else f"{error_prefix} {url}"
    open_url = opener if opener is not None else request.urlopen

    for attempt in range(max_retries):
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(url, data=data, method=method, headers=headers)
        try:
            with open_url(req, timeout=timeout) as resp:
                if on_response is not None:
                    on_response(resp)
                raw = resp.read()
                if not raw:
                    return {}
                try:
                    return json.loads(raw)
                except json.JSONDecodeError as e:
                    snippet = raw.decode(errors="replace")[:300]
                    raise RuntimeError(
                        f"{label} -> HTTP {resp.status} returned non-JSON: {mask_sensitive(snippet)}"
                    ) from e
        except url_error.HTTPError as e:
            content = e.read().decode(errors="replace") if hasattr(e, "read") else ""
            if rate_limit_handler is not None:
                wait = rate_limit_handler(e, content, attempt, max_retries)
                if wait is not None:
                    time.sleep(wait)
                    continue
            if e.code == 429 and attempt < max_retries - 1:
                retry_header = e.headers.get("Retry-After") if e.headers is not None else None
                wait = parse_retry_after(retry_header)
                if wait is None:
                    wait = (2 ** attempt) + 5
                log(f"[RATELIM] 429 rate limit hit. Waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            if e.code >= 500 and attempt < max_retries - 1:
                wait = (2 ** attempt) + 5
                dbg.warning(
                    "http_json_request: server error %d on attempt %d/%d for %s: sleeping %ds",
                    e.code, attempt + 1, max_retries, label, wait, exc_info=True,
                )
                time.sleep(wait)
                continue
            raise RuntimeError(f"{label} -> HTTP {e.code}: {mask_sensitive(content)}") from e
