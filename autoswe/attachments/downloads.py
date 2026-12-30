"""Raw HTTP download helpers for the attachment layer (issue #290).

Kept deliberately small and urllib-based: attachment bytes are untrusted
input, and the only invariants enforced here are the size cap (checked
*before* any bytes touch disk) and a hard timeout. All failures surface as
:class:`DownloadError` with a machine-readable ``code`` so callers can
distinguish the GitHub Mechanism-A 404 (which triggers the Mechanism-B
fallback) from anything else.
"""
from __future__ import annotations

import ipaddress
import socket
from collections.abc import Collection
from dataclasses import dataclass
from urllib import error as url_error
from urllib import request
from urllib.parse import urljoin, urlsplit

_DOWNLOAD_TIMEOUT_SEC = 60.0
_CHUNK = 64 * 1024


@dataclass
class DownloadError(Exception):
    """A failed attachment download.

    ``code`` is one of ``"http_<status>"``, ``"too_large"``,
    ``"bad_scheme"`` (non-https URL rejected by the scheme allowlist),
    ``"blocked_host"`` (disallowed host, internal hostname, or
    private/loopback/link-local/metadata IP), or ``"transport"``
    (network failure / timeout / malformed-response error).
    """

    url: str
    code: str
    message: str = ""

    def __str__(self) -> str:
        # The url may be a Mechanism-B signed private-image URL carrying a
        # short-lived JWT in the query string — a credential. Strip the query
        # so the signed segment never reaches a log line (the path is not
        # secret and is kept for correlation).
        return (
            f"{type(self).__name__}({self.code}): "
            f"{_safe_url(self.url)}: {self.message}"
        )


def _safe_url(url: str) -> str:
    """Return *url* with its query string removed, for safe logging.

    Signed ``private-user-images`` URLs carry a scoped, ~300s-TTL JWT in the
    query string; it is a credential and must never appear in logs. Only the
    non-secret path is retained. Idempotent on query-free URLs.
    """
    return (url or "").split("?", 1)[0]


_ALLOWED_SCHEMES = ("https",)
_BLOCKED_HOSTNAMES = frozenset({"localhost", "metadata.google.internal"})
_CROSS_ORIGIN_STRIP_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for private, loopback, link-local, multicast, reserved,
    unspecified, or IPv4-mapped IPv6 addresses wrapping any of those."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_blocked_ip(ip.ipv4_mapped)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_host_allowed(host: str, allowed_hosts: Collection[str] | None) -> bool:
    """Check *host* against an optional allowlist.

    Entries are normalized lowercase without a trailing dot. When
    *allowed_hosts* is ``None``, any host is allowed (subject to scheme and
    IP/hostname SSRF checks). A dot-prefixed entry (e.g.
    ``".visualstudio.com"``) matches subdomains only, not lookalikes like
    ``"evilvisualstudio.com"``.
    """
    if allowed_hosts is None:
        return True
    norm_host = (host or "").lower().rstrip(".")
    for entry in allowed_hosts:
        norm_entry = (entry or "").lower().rstrip(".")
        if not norm_entry:
            continue
        if norm_entry.startswith("."):
            if norm_host.endswith(norm_entry):
                return True
        elif norm_host == norm_entry:
            return True
    return False


def _check_resolved_ips(host: str, port: int, url: str) -> None:
    """Resolve *host* via DNS and reject if any address is blocked."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise DownloadError(url, "transport", str(e)) from e
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_blocked_ip(ip):
            raise DownloadError(
                url,
                "blocked_host",
                f"host {host!r} resolved to blocked IP {ip}",
            )


def _validate_target(
    url: str,
    *,
    allowed_hosts: Collection[str] | None = None,
    check_dns: bool = True,
) -> None:
    """Validate that *url* is an allowed HTTPS target with no SSRF IP."""
    parsed = urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise DownloadError(
            url,
            "bad_scheme",
            f"scheme {scheme!r} not allowed (https only)",
        )
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise DownloadError(url, "blocked_host", "missing hostname")
    if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost"):
        raise DownloadError(url, "blocked_host", f"host {host!r} is blocked")

    ip_literal = host.strip("[]").split("%", 1)[0]
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None
    try:
        ip = ipaddress.ip_address(ip_literal)
    except ValueError:
        ip = None
    if ip is not None and _is_blocked_ip(ip):
        raise DownloadError(url, "blocked_host", f"IP {ip} is blocked")

    if not _is_host_allowed(host, allowed_hosts):
        raise DownloadError(url, "blocked_host", f"host {host!r} is not allowed")

    if check_dns and ip is None:
        try:
            port = parsed.port or 443
        except ValueError as e:
            raise DownloadError(url, "blocked_host", f"invalid port: {e}") from e
        _check_resolved_ips(host, port, url)


def _origin(url: str) -> tuple[str, str, int]:
    """Return the normalized ``(scheme, host, port)`` origin tuple."""
    parsed = urlsplit((url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        if scheme == "https":
            port = 443
        elif scheme == "http":
            port = 80
        else:
            port = 0
    return (scheme, host, port)


class _SchemeSafeRedirectHandler(request.HTTPRedirectHandler):
    """Follows redirects only to allowed HTTPS targets and strips credentials
    across cross-origin hops.

    urllib's stock handler would let a ``Location: file:///etc/passwd`` hop
    read a LOCAL file through this sink. The validation lives in
    ``http_error_302`` (the single dispatch entry the 301/302/303/307/308
    aliases share), not in ``redirect_request``, because CPython ≥3.10.12
    pre-checks the target there and raises its own ``HTTPError`` (surfacing
    here as ``http_302``, not ``bad_scheme``) while still allowing ``ftp://``
    targets through to ``redirect_request``. Overriding the dispatch entry
    keeps the sink's error contract deterministic across versions.

    A raised :class:`DownloadError` propagates out of ``OpenerDirector.open``
    (urllib only swallows ``HTTPError`` in this path), so callers see exactly
    the same failure shape as the initial-URL guard.
    """

    def __init__(
        self,
        *,
        allowed_hosts: Collection[str] | None = None,
        check_dns: bool = True,
    ) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._check_dns = check_dns

    def http_error_302(self, req, fp, code, msg, headers):
        target = None
        if "location" in headers:
            target = headers["location"]
        elif "uri" in headers:
            target = headers["uri"]
        if target:
            target_url = urljoin(req.full_url, str(target).strip())
            try:
                _validate_target(
                    target_url,
                    allowed_hosts=self._allowed_hosts,
                    check_dns=self._check_dns,
                )
            except DownloadError as e:
                raise DownloadError(req.full_url, e.code, e.message) from e
        return super().http_error_302(req, fp, code, msg, headers)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and _origin(req.full_url) != _origin(newurl):
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map.keys()):
                    if key.lower() in _CROSS_ORIGIN_STRIP_HEADERS:
                        del hdr_map[key]
        return new_req


# Every redirect code the base class dispatches must go through the hardened
# override. 308 handling only exists on newer CPythons — alias only if present
# so this never *adds* redirect support a base Python does not have.
for _code in (301, 303, 307, 308):
    if hasattr(request.HTTPRedirectHandler, f"http_error_{_code}"):
        setattr(
            _SchemeSafeRedirectHandler, f"http_error_{_code}",
            _SchemeSafeRedirectHandler.http_error_302,
        )


def _build_opener(
    *,
    allowed_hosts: Collection[str] | None = None,
    check_dns: bool = True,
) -> request.OpenerDirector:
    """Opener that follows redirects (allowed HTTPS targets only, stripping
    credentials on cross-origin hops) and sends no cookies (fresh per call).

    Passing a *subclass instance* of ``HTTPRedirectHandler`` makes
    ``build_opener`` skip the stock redirect handler entirely (it removes any
    default whose class the passed instance is an instance of), so the scheme
    check cannot be shadowed by a second handler in the dispatch chain.
    """
    return request.build_opener(
        _SchemeSafeRedirectHandler(allowed_hosts=allowed_hosts, check_dns=check_dns)
    )


def download_bytes(
    url: str,
    *,
    max_bytes: int,
    headers: dict[str, str] | None = None,
    opener: request.OpenerDirector | None = None,
    allowed_hosts: Collection[str] | None = None,
) -> bytes:
    """GET *url* following redirects, returning at most *max_bytes*.

    Raises :class:`DownloadError` — never returns partial data. The size cap
    is enforced while streaming so a file larger than *max_bytes* never
    occupies more than one chunk of memory and nothing is returned.

    This is the single download sink, so the HTTPS scheme allowlist, SSRF
    IP/hostname checks, and optional host allowlist live here — for the
    initial URL *and*, via :func:`_build_opener`, for every redirect target.
    """
    check_dns = opener is None
    _validate_target(url, allowed_hosts=allowed_hosts, check_dns=check_dns)
    opener = opener or _build_opener(allowed_hosts=allowed_hosts, check_dns=check_dns)
    req = request.Request(url, headers=headers or {}, method="GET")
    try:
        with opener.open(req, timeout=_DOWNLOAD_TIMEOUT_SEC) as resp:
            parts: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise DownloadError(url, "too_large", f"exceeds {max_bytes} bytes")
                parts.append(chunk)
            return b"".join(parts)
    except DownloadError:
        raise
    except url_error.HTTPError as e:
        raise DownloadError(url, f"http_{e.code}", f"HTTP {e.code}") from e
    except url_error.URLError as e:
        raise DownloadError(url, "transport", str(e.reason)) from e
    except Exception as e:
        # The docstring's contract: *every* failure surfaces as
        # DownloadError. Covers TimeoutError/OSError and urllib leaks that
        # are neither — e.g. http.client.HTTPException (BadStatusLine /
        # RemoteDisconnected on a malformed response) — so no raw error
        # escapes this sink.
        raise DownloadError(url, "transport", str(e)) from e


def is_http_error_code(code: str | None, *status: int) -> bool:
    """True when a :class:`DownloadError` code is HTTP *status* (any of)."""
    if not code:
        return False
    return code in {f"http_{s}" for s in status}
