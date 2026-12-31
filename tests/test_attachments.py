"""Tests for the attachment ingestion layer (issue #290).

Covers, through the existing test seams (provider mocks + a fake
signed-URL HTTP server via ``urllib`` patching):
- discovery regex (body + comments, dedup)
- Mechanism A -> Mechanism B fallback
- temp-dir lifecycle (create / cleanup / stale sweep)
- naming + magic-byte sniff
- path-traversal guard rejection
- cap enforcement (per-file + total)
- manifest injection into plan/fix/review prompts
- best-effort failure (warning, no task failure)
"""
from __future__ import annotations

import io
import time
import urllib.request

import pytest

# ---------------------------------------------------------------------------
# A stable 36-char UUID (8-4-4-4-12) for fixture URLs.
# ---------------------------------------------------------------------------
_UUID = "b45006e0-fabd-43a6-8d81-789330c687d7"
_UUID2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_ASSET_URL = f"https://github.com/user-attachments/assets/{_UUID}"
_ASSET_URL2 = f"https://github.com/user-attachments/assets/{_UUID2}"


# ============================================================================
# Discovery
# ============================================================================

class TestDiscovery:
    def test_discovers_in_body(self):
        from autoswe.attachments.github import discover_github_assets

        body = f"Here is the failing input: { _ASSET_URL }\n"
        ctxs = discover_github_assets(body, [])
        assert len(ctxs) == 1
        assert ctxs[0].url == _ASSET_URL
        assert ctxs[0].source == "issue"

    def test_discovers_in_comments(self):
        from autoswe.attachments.github import discover_github_assets

        comments = [{"id": 11, "body": f"see {_ASSET_URL}"}]
        ctxs = discover_github_assets("", comments)
        assert len(ctxs) == 1
        assert ctxs[0].source == "comment:11"
        assert ctxs[0].comment_id == 11

    def test_dedupes_across_body_and_comment(self):
        from autoswe.attachments.github import discover_github_assets

        body = f"body has {_ASSET_URL}"
        comments = [{"id": 1, "body": f"comment has {_ASSET_URL} again"}]
        ctxs = discover_github_assets(body, comments)
        assert len(ctxs) == 1

    def test_discovers_multiple_distinct(self):
        from autoswe.attachments.github import discover_github_assets

        body = f"{_ASSET_URL} and {_ASSET_URL2}"
        ctxs = discover_github_assets(body, [])
        assert [c.url for c in ctxs] == [_ASSET_URL, _ASSET_URL2]

    def test_no_match(self):
        from autoswe.attachments.github import discover_github_assets

        ctxs = discover_github_assets("no attachments here", [])
        assert ctxs == []

    def test_requires_36_char_uuid(self):
        from autoswe.attachments.github import discover_github_assets

        # Too short — should not match.
        bad = "https://github.com/user-attachments/assets/abc123"
        assert discover_github_assets(bad, []) == []

    def test_discovers_uppercase_and_mixed_case_uuid(self):
        from autoswe.attachments.github import discover_github_assets

        upper_url = f"https://github.com/user-attachments/assets/{_UUID.upper()}"
        mixed_uuid = "B45006e0-FABD-43a6-8D81-789330c687D7"
        mixed_url = f"https://github.com/user-attachments/assets/{mixed_uuid}"
        ctxs = discover_github_assets(f"{upper_url} {mixed_url}", [])
        assert [c.url for c in ctxs] == [upper_url, mixed_url]

    def test_embedded_image_captures_alt(self):
        from autoswe.attachments.github import discover_github_assets

        body = f"![failing-input.csv]({_ASSET_URL})"
        ctxs = discover_github_assets(body, [])
        assert ctxs[0].alt == "failing-input.csv"

    def test_plain_link_has_no_alt(self):
        from autoswe.attachments.github import discover_github_assets

        body = f"[the file]({_ASSET_URL})"
        ctxs = discover_github_assets(body, [])
        assert ctxs[0].alt is None


# ============================================================================
# Naming + magic-byte sniff
# ============================================================================

class TestNaming:
    def test_is_trusted_name_accepts(self):
        from autoswe.attachments.naming import is_trusted_name

        assert is_trusted_name("data.csv")
        assert is_trusted_name("my file.png")
        assert is_trusted_name("A-b_c.txt")

    def test_is_trusted_name_rejects_traversal(self):
        from autoswe.attachments.naming import is_trusted_name

        assert not is_trusted_name("../etc/passwd")
        assert not is_trusted_name("a/../../b.csv")
        assert not is_trusted_name("..hidden.csv")
        assert not is_trusted_name("/abs/path.csv")
        assert not is_trusted_name(r"C:\win\evil.csv")
        assert not is_trusted_name("a\\b.csv")
        assert not is_trusted_name("C:evil.csv")

    def test_is_trusted_name_rejects_empty_and_long(self):
        from autoswe.attachments.naming import is_trusted_name

        assert not is_trusted_name("")
        assert not is_trusted_name(None)
        assert not is_trusted_name("x" * 500)

    def test_sniff_png(self):
        from autoswe.attachments.naming import sniff_content

        data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        ext, ctype = sniff_content(data)
        assert ext == "png"
        assert ctype == "image/png"

    def test_sniff_jpeg(self):
        from autoswe.attachments.naming import sniff_content

        assert sniff_content(b"\xff\xd8\xff\xe0" + b"\x00" * 16) == ("jpg", "image/jpeg")

    def test_sniff_pdf(self):
        from autoswe.attachments.naming import sniff_content

        assert sniff_content(b"%PDF-1.4 hello") == ("pdf", "application/pdf")

    def test_sniff_gzip(self):
        from autoswe.attachments.naming import sniff_content

        assert sniff_content(b"\x1f\x8b" + b"\x00" * 16) == ("gz", "application/gzip")

    def test_sniff_text(self):
        from autoswe.attachments.naming import sniff_content

        ext, ctype = sniff_content(b"col1,col2\n1,2\n3,4\n")
        assert ext == "txt"
        assert ctype == "text/plain"

    def test_sniff_unknown_binary(self):
        from autoswe.attachments.naming import sniff_content

        ext, ctype = sniff_content(b"\x00\x01\x02\xff\xfe\x00")
        assert ext == "bin"
        assert ctype == "application/octet-stream"

    def test_pick_prefers_trusted_provider_name(self):
        from autoswe.attachments.naming import pick_filename

        name = pick_filename("report.csv", b"data", set(), 1)
        assert name == "report.csv"

    def test_pick_sniffs_when_no_name(self):
        from autoswe.attachments.naming import pick_filename

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        name = pick_filename(None, png, set(), 1)
        assert name == "attachment-1.png"

    def test_pick_sniffs_when_name_untrusted(self):
        from autoswe.attachments.naming import pick_filename

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        name = pick_filename("../../evil.png", png, set(), 1)
        assert name == "attachment-1.png"
        # No path separators — stays flat.
        assert "/" not in name and "\\" not in name and ".." not in name

    def test_pick_dedupes(self):
        from autoswe.attachments.naming import pick_filename

        used: set[str] = set()
        n1 = pick_filename("data.csv", b"x", used, 1)
        n2 = pick_filename("data.csv", b"x", used, 2)
        assert n1 == "data.csv"
        assert n2 != n1
        assert n2.startswith("data-")

    def test_pick_trailing_dot_name_kept_without_dot(self):
        """F-2: a trusted name ending in ``.`` (e.g. ``data.csv.``) is kept with
        the trailing dot stripped, rather than discarded to sniffed naming
        (Requirement 3: prefer the provider name when trustworthy)."""
        from autoswe.attachments.naming import pick_filename

        name = pick_filename("data.csv.", b"x", set(), 1)
        assert name == "data.csv"
        # A plain trailing dot with no extension still resolves to the base.
        assert pick_filename("notes.", b"x", set(), 1) == "notes"
        # An extensionless trusted name (no dot at all) is kept verbatim.
        assert pick_filename("README", b"x", set(), 1) == "README"

    def test_is_trusted_name_rejects_windows_reserved_and_ads(self):
        from autoswe.attachments.naming import is_trusted_name

        for bad in (
            "CON", "con", "PRN", "AUX", "NUL",
            "COM1", "COM9", "LPT1", "LPT9",
            "CON.txt", "nul.pdf", "com1.tar.gz",
            "report.pdf:Zone.Identifier", "notes:stream",
        ):
            assert not is_trusted_name(bad), f"expected {bad!r} to be rejected"

    def test_pick_sanitizes_windows_reserved_names(self):
        from autoswe.attachments.naming import pick_filename

        assert pick_filename("CON.txt", b"hello", set(), 1) == "_CON.txt"
        assert pick_filename("nul.pdf", b"%PDF-1.4", set(), 2) == "_nul.pdf"
        assert pick_filename("AUX", b"hello", set(), 3) == "_AUX"
        assert pick_filename("COM1.log", b"hello", set(), 4) == "_COM1.log"
        assert pick_filename("LPT9.csv", b"hello", set(), 5) == "_LPT9.csv"

    def test_pick_rejects_ads_colons(self):
        from autoswe.attachments.naming import pick_filename

        name = pick_filename("report.pdf:Zone.Identifier", b"%PDF-1.4", set(), 1)
        assert name == "attachment-1.pdf"
        assert ":" not in name

    def test_pick_dedupes_case_insensitively(self):
        from autoswe.attachments.naming import pick_filename

        used: set[str] = set()
        n1 = pick_filename("Report.pdf", b"%PDF-1.4", used, 1)
        n2 = pick_filename("report.pdf", b"%PDF-1.4", used, 2)
        n3 = pick_filename("REPORT.PDF", b"%PDF-1.4", used, 3)
        assert n1 == "Report.pdf"
        assert len({n1.lower(), n2.lower(), n3.lower()}) == 3


# ============================================================================
# Downloads: cap + error classification (no network)
# ============================================================================

class TestDownloads:
    def test_download_error_is_http(self):
        from autoswe.attachments import downloads

        assert downloads.is_http_error_code("http_404", 404)
        assert not downloads.is_http_error_code("http_500", 404)
        assert not downloads.is_http_error_code("transport", 404)

    def test_download_error_str_redacts_signed_url_jwt(self, monkeypatch):
        """A failed Mechanism-B signed-URL download must not leak the short-lived
        JWT (``?jwt=*** query segment) into the error string — it is a
        credential and ends up in warning logs (round-5 MEDIUM)."""
        from autoswe.attachments import downloads

        signed = (
            "https://private-user-images.githubusercontent.com/repo/abc/"
            "?jwt=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.SECRET-PAYLOAD&cmk=foo"
        )
        err = downloads.DownloadError(signed, "http_500", "server error")
        text = str(err)
        # The path (for correlation) survives; the query string does not.
        assert "private-user-images.githubusercontent.com/repo/abc" in text
        assert "jwt=" not in text
        assert "SECRET-PAYLOAD" not in text
        assert "cmk=" not in text
        assert "?" not in text

        # _safe_url is the single sink used by __str__.
        assert downloads._safe_url(signed) == "https://private-user-images.githubusercontent.com/repo/abc/"
        assert downloads._safe_url("https://x/y") == "https://x/y"  # idempotent, query-free

    def test_ingest_log_message_has_no_jwt(self, monkeypatch):
        """End-to-end: a failed GitHub download's ingest warning carries the
        asset path but no signed ``?jwt=`` segment."""
        import logging

        from autoswe.attachments import downloads as dl
        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        def fake_download(url, **k):
            raise dl.DownloadError(url, "http_500", "boom")

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(gh, "fetch_html_body", lambda *a, **k: "")  # force B to fail

        captured = []

        class _Capture(logging.Handler):
            def emit(self, record):
                captured.append(record.getMessage())

        # Route the attachment warning into our capture.
        cap = _Capture()
        ingest_dbg = ingest.dbg
        ingest_dbg.addHandler(cap)
        try:
            ingest.ingest_task_attachments(
                _StubTracker(), 1, f"see {_ASSET_URL}", [],
                {"ATTACHMENTS_ENABLED": True},
                {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
            )
        finally:
            ingest_dbg.removeHandler(cap)

        # A warning was emitted for the failed asset.
        warnings = [m for m in captured if "failed" in m]
        assert warnings, "expected a failure warning"
        for m in warnings:
            assert "jwt=" not in m
            assert "SECRET" not in m
            # The plain asset URL (the log's first %s) is a github.com path, not a signed URL.
            assert _ASSET_URL in m

    def test_download_too_large(self, monkeypatch):
        from autoswe.attachments import downloads

        max_bytes = 100

        def fake_open(req, timeout):
            class Resp:
                def __init__(self):
                    self._first = True

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, size):
                    if self._first:
                        self._first = False
                        return b"\x00" * (max_bytes + 10)
                    return b""

            return Resp()

        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(
            urllib.request.OpenerDirector, "open",
            lambda self, req, timeout=None: fake_open(req, timeout),
        )
        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://x/a", max_bytes=max_bytes)
        assert exc.value.code == "too_large"

    def test_download_http_error_404(self, monkeypatch):
        from urllib import error as url_error

        from autoswe.attachments import downloads

        def fake_open(req, timeout):
            raise url_error.HTTPError("https://x/a", 404, "Not Found", {}, io.BytesIO(b""))

        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(
            urllib.request.OpenerDirector, "open",
            lambda self, req, timeout=None: fake_open(req, timeout),
        )
        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://x/a", max_bytes=100)
        assert exc.value.code == "http_404"

    def test_download_rejects_non_http_scheme(self):
        """Trust boundary at the single download sink: urllib's default
        opener ships a ``file://`` handler, so a non-http(s) URL — e.g. a
        crafted Azure ``relations[]`` entry — would read a LOCAL file into
        the temp dir. The scheme allowlist rejects it before any opener is
        touched."""
        from autoswe.attachments import downloads

        class ExplodingOpener:
            def open(self, req, timeout=None):
                raise AssertionError("opener must not be touched for a bad scheme")

        bad = [
            "file:///etc/passwd",
            "FILE:///etc/passwd",          # scheme case-insensitivity
            "ftp://host/x",
            "data:text/html,pwned",
            "javascript:alert(1)",
            "",                            # empty URL
            "example.com/x",               # schemeless
        ]
        for url in bad:
            with pytest.raises(downloads.DownloadError) as exc:
                downloads.download_bytes(url, max_bytes=10, opener=ExplodingOpener())
            assert exc.value.code == "bad_scheme", url

    def test_download_accepts_https(self):
        """The allowlist admits https (and http) untouched — guard is
        scheme-based, not URL-content-based."""
        from autoswe.attachments import downloads

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=None):
                data, self._payload = self._payload, b""
                return data

            _payload = b"ok"

        opened = []

        class FakeOpener:
            def open(self, req, timeout=None):
                opened.append(req.full_url)
                return Resp()

        assert downloads.download_bytes(
            "https://x/y", max_bytes=10, opener=FakeOpener(),
        ) == b"ok"
        assert opened == ["https://x/y"]

    def test_download_rejects_file_scheme_via_redirect(self, monkeypatch):
        """Round-5 MEDIUM: the scheme allowlist must survive a redirect hop.
        A 302 whose ``Location:`` is ``file:///etc/passwd``, driven
        end-to-end through ``download_bytes`` with the DEFAULT opener, must
        surface as ``DownloadError(bad_scheme)`` — never a local read. The
        transport is stubbed below the opener (HTTPSHandler.https_open), so
        the real redirect-dispatch machinery runs, including the hardened
        ``_SchemeSafeRedirectHandler`` wired in by ``_build_opener``."""
        from autoswe.attachments import downloads

        opened = []

        class Resp302:
            # urllib's HTTPErrorProcessor reads .code/.msg/.info() to dispatch
            # 3xx errors; .info() feeds the Location lookup in the redirect
            # handler. A plain dict supports the ``in`` + [] access both use.
            code = 302
            msg = "Found"

            def __init__(self, url):
                self.url = url
                self.headers = {"location": "file:///etc/passwd"}

            def info(self):
                return self.headers

            def read(self, _n=-1):
                return b""

            def close(self):
                pass

            def getcode(self):
                return self.code

        def fake_open(self, req):
            opened.append(req.full_url)
            return Resp302(req.full_url)

        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(
            downloads.request.HTTPSHandler, "https_open", fake_open,
        )

        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://x.example/a", max_bytes=100)
        assert exc.value.code == "bad_scheme"
        # The error carries the ORIGINAL url (correlation), not the target.
        assert exc.value.url == "https://x.example/a"
        # Only the initial request was ever opened; file:// was not.
        assert opened == ["https://x.example/a"]

    def test_download_allows_https_to_https_redirect(self, monkeypatch):
        """The redirect guard must not break legitimate redirects: an
        https -> https hop still resolves and the payload downloads."""
        from autoswe.attachments import downloads

        payload = b"redirected-bytes"
        opened = []

        class Resp302:
            code = 302
            msg = "Found"

            def __init__(self, url):
                self.url = url
                self.headers = {"location": "https://cdn.example/x.png"}

            def info(self):
                return self.headers

            def read(self, _n=-1):
                return b""

            def close(self):
                pass

            def getcode(self):
                return self.code

        class Resp200:
            code = 200
            msg = "OK"

            def __init__(self, url):
                self.url = url
                self.headers = {}
                self._left = payload

            def info(self):
                return self.headers

            def read(self, _n=-1):
                out, self._left = self._left, b""
                return out

            def close(self):
                pass

            def getcode(self):
                return self.code

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def fake_open(self, req):
            opened.append(req.full_url)
            if req.full_url == "https://x.example/a":
                return Resp302(req.full_url)
            return Resp200(req.full_url)

        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(
            downloads.request.HTTPSHandler, "https_open", fake_open,
        )

        assert downloads.download_bytes("https://x.example/a", max_bytes=100) == payload
        assert opened == ["https://x.example/a", "https://cdn.example/x.png"]

    def test_download_rejects_http_scheme_direct_and_redirect(self, monkeypatch):
        from autoswe.attachments import downloads

        class ExplodingOpener:
            def open(self, req, timeout=None):
                raise AssertionError("opener must not be called for http://")

        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("http://example.com/a", max_bytes=10, opener=ExplodingOpener())
        assert exc.value.code == "bad_scheme"

        class Resp302:
            code = 302
            msg = "Found"
            headers = {"location": "http://example.com/downgraded"}

            def info(self):
                return self.headers

            def read(self, _n=-1):
                return b""

            def close(self):
                pass

            def getcode(self):
                return self.code

        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(
            downloads.request.HTTPSHandler, "https_open", lambda self, req: Resp302(),
        )
        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://x.example/a", max_bytes=100)
        assert exc.value.code == "bad_scheme"
        assert exc.value.url == "https://x.example/a"

    @pytest.mark.parametrize("url", [
        "https://127.0.0.1/secret",
        "https://10.0.0.1/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/secret",
        "https://[::ffff:127.0.0.1]/secret",
        "https://localhost/secret",
        "https://sub.localhost/secret",
        "https://metadata.google.internal/computeMetadata/v1/",
    ])
    def test_download_blocks_literal_ssrf_targets(self, url):
        from autoswe.attachments import downloads

        class ExplodingOpener:
            def open(self, req, timeout=None):
                raise AssertionError(f"opener must not be called for {url}")

        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes(url, max_bytes=10, opener=ExplodingOpener())
        assert exc.value.code == "blocked_host"

    def test_download_blocks_dns_resolving_to_private_ip(self, monkeypatch):
        from autoswe.attachments import downloads

        # Initial URL resolves to loopback
        monkeypatch.setattr(
            downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("127.0.0.1", port))],
        )
        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://rebind.example/a", max_bytes=100)
        assert exc.value.code == "blocked_host"

        # Redirect target resolves to metadata IP
        class Resp302:
            code = 302
            msg = "Found"
            headers = {"location": "https://meta.example/latest"}

            def info(self):
                return self.headers

            def read(self, _n=-1):
                return b""

            def close(self):
                pass

            def getcode(self):
                return self.code

        def fake_getaddrinfo(host, port, type=0):
            if host == "meta.example":
                return [(2, 1, 6, "", ("169.254.169.254", port))]
            return [(2, 1, 6, "", ("93.184.216.34", port))]

        monkeypatch.setattr(downloads.socket, "getaddrinfo", fake_getaddrinfo)
        monkeypatch.setattr(
            downloads.request.HTTPSHandler, "https_open", lambda self, req: Resp302(),
        )
        with pytest.raises(downloads.DownloadError) as exc:
            downloads.download_bytes("https://x.example/a", max_bytes=100)
        assert exc.value.code == "blocked_host"
        assert exc.value.url == "https://x.example/a"

    def test_download_allowed_hosts_matching(self):
        from autoswe.attachments import downloads

        allow = frozenset({"dev.azure.com", ".visualstudio.com"})
        assert downloads._is_host_allowed("dev.azure.com", allow)
        assert downloads._is_host_allowed("DEV.AZURE.COM.", allow)
        assert downloads._is_host_allowed("myorg.visualstudio.com", allow)
        assert not downloads._is_host_allowed("evilvisualstudio.com", allow)
        assert not downloads._is_host_allowed("evil.example", allow)
        assert downloads._is_host_allowed("anything.example", None)

    def test_redirect_strips_credentials_cross_origin_only(self):
        from autoswe.attachments import downloads

        handler = downloads._SchemeSafeRedirectHandler()
        orig = urllib.request.Request(
            "https://dev.azure.com/org/proj/a",
            headers={
                "Authorization": "Basic secret",
                "Proxy-Authorization": "Basic proxy",
                "Cookie": "sid=123",
                "Accept": "*/*",
            },
        )
        orig.add_unredirected_header("Authorization", "Basic secret-unred")
        orig.add_unredirected_header("Cookie", "sid=456")

        # Cross-origin strips sensitive headers from both maps
        cross = handler.redirect_request(
            orig, io.BytesIO(b""), 302, "Found", {}, "https://cdn.example/file",
        )
        assert cross is not None
        for hdr_map in (cross.headers, cross.unredirected_hdrs):
            lower_keys = {k.lower() for k in hdr_map}
            assert "authorization" not in lower_keys
            assert "proxy-authorization" not in lower_keys
            assert "cookie" not in lower_keys
        assert cross.get_header("Accept") == "*/*"

        # Same-origin preserves Authorization
        same = handler.redirect_request(
            orig, io.BytesIO(b""), 302, "Found", {}, "https://dev.azure.com/org/proj/b",
        )
        assert same is not None
        assert same.get_header("Authorization") == "Basic secret"


# ============================================================================
# GitHub A -> B fallback
# ============================================================================

class TestGithubFallback:
    def test_mechanism_a_success_no_b(self, monkeypatch):
        """When Mechanism A (plain GET) succeeds, Mechanism B is never invoked."""
        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        html_calls = []

        def fake_download(url, *, max_bytes, headers=None, opener=None):
            if url.startswith("https://private-user-images."):
                html_calls.append("signed")
                return png
            return png  # plain mechanism A

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(gh, "fetch_html_body", lambda *a, **k: (_ for _ in ()).throw(AssertionError("B called")))

        data = gh.download_github_asset(
            _ASSET_URL, owner="o", repo="r", issue_num=1, token="t", max_bytes=1024,
        )
        assert data == png
        assert not html_calls

    def test_mechanism_b_fallback_on_404(self, monkeypatch):
        """On a 404 from Mechanism A, Mechanism B fetches html + signed URL."""
        from autoswe.attachments import downloads
        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        def fake_download(url, *, max_bytes, headers=None, opener=None):
            if url.startswith("https://private-user-images."):
                return png
            raise downloads.DownloadError(url, "http_404", "HTTP 404")

        signed = f"https://private-user-images.githubusercontent.com/1/{_UUID}?jwt=abc"
        html_body = f'<p><img src="{signed}" /></p>'

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(gh, "fetch_html_body", lambda *a, **k: html_body)

        ctx = gh.AssetContext(url=_ASSET_URL, source="issue", body=f"{_ASSET_URL}")
        data = gh.download_github_asset(
            _ASSET_URL, owner="o", repo="r", issue_num=1, token="t", max_bytes=1024,
            context=ctx,
        )
        assert data == png

    def test_mechanism_b_forwards_injected_opener_to_html_fetch(self):
        """Round-2 MEDIUM: the injected opener must honor the html+json
        re-fetch too (symmetric seam). Drives the WHOLE A→404→B flow with
        only an opener — no ``fetch_html_body``/``download_bytes`` patches —
        asserting the api.github.com request carried the html+json media type
        and the signed URL came back through the same opener."""
        import json
        from urllib import error as url_error

        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        signed = f"https://private-user-images.githubusercontent.com/1/555-{_UUID}.png?jwt=tok"
        accepts = []

        class Resp:
            def __init__(self, payload):
                self._remaining = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=None):
                chunk, self._remaining = self._remaining, b""
                return chunk

        class RoutingOpener:
            def open(self, req, timeout=None):
                url = req.full_url
                accepts.append(req.get_header("Accept"))
                if url.startswith("https://api.github.com"):
                    html = json.dumps({"body_html": f'<img src="{signed}" />'})
                    return Resp(html.encode())
                if url.startswith("https://private-user-images."):
                    return Resp(png)
                raise url_error.HTTPError(url, 404, "Not Found", {}, None)

        ctx = gh.AssetContext(url=_ASSET_URL, source="issue", body=_ASSET_URL)
        data = gh.download_github_asset(
            _ASSET_URL, owner="o", repo="r", issue_num=1, token="t", max_bytes=1024,
            context=ctx, opener=RoutingOpener(),
        )
        assert data == png
        # The html+json refetch went through the SAME injected opener.
        assert "application/vnd.github.html+json" in accepts

    def test_mechanism_b_no_signed_url_warns(self, monkeypatch):
        """Plain-link on a private repo -> no signed URL -> no_signed_url error."""
        from autoswe.attachments import downloads
        from autoswe.attachments import github as gh

        def fake_download(url, *, max_bytes, headers=None, opener=None):
            raise downloads.DownloadError(url, "http_404", "HTTP 404")

        # html body has NO private-user-images signed URL for this asset.
        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(
            gh, "fetch_html_body",
            lambda *a, **k: '<p><a href="https://github.com/user-attachments/assets/x">file</a></p>',
        )

        ctx = gh.AssetContext(url=_ASSET_URL, source="issue", body=f"{_ASSET_URL}")
        with pytest.raises(downloads.DownloadError) as exc:
            gh.download_github_asset(
                _ASSET_URL, owner="o", repo="r", issue_num=1, token="t", max_bytes=1024,
                context=ctx,
            )
        assert exc.value.code == "no_signed_url"

    def test_find_signed_url_matches_asset_id(self):
        from autoswe.attachments.github import find_signed_url

        signed = f"https://private-user-images.githubusercontent.com/1/{_UUID}?jwt=z"
        html = f'<img src="{signed}">'
        assert find_signed_url(html, _ASSET_URL) == signed
        # A different asset id is not matched.
        assert find_signed_url(html, _ASSET_URL2) is None

    def test_find_signed_url_full_base64_jwt(self):
        """Regression (live 2026-10-10): a real GitHub signed URL carries a
        base64url JWT whose segments contain ``s`` and ``/``.

        The delimiter class must use the whitespace escape (backslash-``s``)
        as a *character class*, not exclude a literal ``s`` — writing
        ``\\s`` inside a raw-string character class makes the regex see
        backslash+``s`` and truncates the URL at the first ``s``, making the
        download 404. The full URL (827 bytes in the live probe) must be
        returned intact.
        """
        from autoswe.attachments.github import find_signed_url

        jwt = (
            "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9"
            ".eyJpc3MiOiJnaXRodWIuY29tIiwiYXVkIjoicmF3LmdpdGh1YnVzZXJjb250ZW50LmNvbSIs"
            "ImtleSI6InVzZXItYXR0YWNobWVudHMvIiwic2lnIjoiYWJjL3Nsb3NoL3Mvc2lnbmF0dXJl" + "/x/s="
        )
        signed = f"https://private-user-images.githubusercontent.com/185386482/670244241-{_UUID}.jpg?jwt={jwt}"
        html = f'<p><img src="{signed}" /></p>'
        assert find_signed_url(html, _ASSET_URL) == signed
        # The extraction must survive a ``s`` and a ``/`` inside the JWT.
        assert "s" in jwt and "/" in jwt
        assert len(find_signed_url(html, _ASSET_URL)) == len(signed)

    def test_fetch_html_body_builds_request(self, monkeypatch):
        """Drive the real ``fetch_html_body`` request construction via an
        injected opener (round-5 MEDIUM): the correct html+json media-type
        header, the per-issue vs per-comment path, and the ``body_html`` JSON
        parse — without hitting the network."""
        import json as _json

        from autoswe.attachments import github as gh

        captured = {}

        def fake_open(req, timeout):
            class Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, _=None):
                    return _json.dumps({"body_html": "<img src='x'>", "id": 7}).encode()

            captured["req"] = req
            captured["timeout"] = timeout
            return Resp()

        out = gh.fetch_html_body("o", "r", 13, None, "tok123", opener=fake_open)
        assert out == "<img src='x'>"
        req = captured["req"]
        assert req.full_url == "https://api.github.com/repos/o/r/issues/13"
        # Mechanism B's custom media type + Bearer auth.
        assert req.get_header("Accept") == "application/vnd.github.html+json"
        assert req.get_header("Authorization") == "Bearer tok123"
        assert captured["timeout"] == 30

        # Comment path (Mechanism B on a comment-hosted asset).
        gh.fetch_html_body("o", "r", 13, 999, "tok123", opener=fake_open)
        assert captured["req"].full_url == "https://api.github.com/repos/o/r/issues/comments/999"

    def test_fetch_html_body_best_effort_empty_on_failure(self, monkeypatch):
        """A failing html+json re-fetch degrades to ``""`` (best-effort) — the
        caller then warns + skips; it never raises."""
        import urllib.error

        from autoswe.attachments import github as gh

        def fake_open(req, timeout):
            raise urllib.error.URLError("connection reset")

        assert gh.fetch_html_body("o", "r", 13, None, "tok", opener=fake_open) == ""
        # A 200 with an empty body_html also yields "".
        def ok_open(req, timeout):
            class Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self, _=None):
                    return b"{}"

            return Resp()

        assert gh.fetch_html_body("o", "r", 13, None, "tok", opener=ok_open) == ""


# ============================================================================
# Mechanism B html-body memoization (review round: one refetch per body)
# ============================================================================

class TestMechanismBBodyCache:
    """N assets sharing one containing body -> ONE html+json refetch (MEDIUM)."""

    _UUID3 = "33333333-4444-5555-6666-777777777777"

    def _fixtures(self, monkeypatch):
        """Patch downloads + fetch_html_body; return (gh, png, html_calls, asset_urls, signed_map)."""
        from autoswe.attachments import downloads
        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        urls = [_ASSET_URL, _ASSET_URL2, f"https://github.com/user-attachments/assets/{self._UUID3}"]
        signed_map = {
            u: f"https://private-user-images.githubusercontent.com/1/555-{u.rsplit('/', 1)[-1]}.png?jwt=tok"
            for u in urls
        }
        html_body = "<p>" + "".join(f'<img src="{s}" />' for s in signed_map.values()) + "</p>"

        def fake_download(url, *, max_bytes, headers=None, opener=None):
            if url.startswith("https://private-user-images."):
                return png
            raise downloads.DownloadError(url, "http_404", "HTTP 404")

        html_calls = []

        def counting_fetch(*a, **k):
            html_calls.append(a)
            return html_body

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(gh, "fetch_html_body", counting_fetch)
        return gh, png, html_calls, urls

    def test_three_assets_one_body_single_fetch(self, monkeypatch):
        """Three assets in ONE comment body: the cache makes Mechanism B refetch
        the containing body exactly once for all three downloads."""
        from autoswe.attachments import github as gh

        gh_mod, png, html_calls, urls = self._fixtures(monkeypatch)
        cache: dict = {}
        for u in urls:
            ctx = gh.AssetContext(url=u, source="comment:42", body="..", comment_id=42)
            data = gh_mod.download_github_asset(
                u, owner="o", repo="r", issue_num=7, token="t", max_bytes=1024,
                context=ctx, html_body_cache=cache,
            )
            assert data == png
        assert len(html_calls) == 1, "expected one html+json refetch for three assets"

    def test_no_cache_param_keeps_per_asset_fetch(self, monkeypatch):
        """Without the optional cache param the old per-asset fetch behavior
        is preserved (seam stays backward-compatible)."""
        from autoswe.attachments import github as gh

        gh_mod, png, html_calls, urls = self._fixtures(monkeypatch)
        for u in urls:
            ctx = gh.AssetContext(url=u, source="comment:42", body="..", comment_id=42)
            gh_mod.download_github_asset(
                u, owner="o", repo="r", issue_num=7, token="t", max_bytes=1024,
                context=ctx,
            )
        assert len(html_calls) == 3

    def test_cache_keyed_per_containing_body(self, monkeypatch):
        """Assets in different bodies (different comment_id / issue body) get
        one fetch each — the cache is per body, not global."""
        from autoswe.attachments import github as gh

        gh_mod, png, html_calls, urls = self._fixtures(monkeypatch)
        cache: dict = {}
        ctxs = [
            gh.AssetContext(url=urls[0], source="issue", body="..", comment_id=None),
            gh.AssetContext(url=urls[1], source="comment:42", body="..", comment_id=42),
            gh.AssetContext(url=urls[2], source="comment:42", body="..", comment_id=42),
        ]
        for ctx in ctxs:
            gh_mod.download_github_asset(
                ctx.url, owner="o", repo="r", issue_num=7, token="t", max_bytes=1024,
                context=ctx, html_body_cache=cache,
            )
        assert len(html_calls) == 2  # issue body once, comment:42 body once

    def test_cache_key_distinguishes_repo_and_issue(self, monkeypatch):
        from autoswe.attachments import github as gh

        ctx = gh.AssetContext(url=_ASSET_URL, source="comment:42", body="..", comment_id=42)
        base = gh.html_body_cache_key("o", "r", 7, ctx)
        assert base == ("o", "r", 7, 42)
        assert gh.html_body_cache_key("o", "r2", 7, ctx) != base
        assert gh.html_body_cache_key("o", "r", 8, ctx) != base
        assert gh.html_body_cache_key("o", "r", 7, None) == ("o", "r", 7, None)


# ============================================================================
# Azure discovery + download
# ============================================================================

class TestAzure:
    def test_discover_attached_file_relations(self):
        from autoswe.attachments import azure as az

        relations = [
            {"rel": "AttachedFile",
             "url": "https://dev.azure.com/o/p/_apis/wit/attachments/aaa",
             "attributes": {"name": "data.csv", "resourceSize": 74}},
            {"rel": "ArtifactLink", "url": "https://x/other"},
        ]
        refs = az.discover_azure_attachments(relations)
        assert len(refs) == 1
        assert refs[0].name == "data.csv"
        assert refs[0].resource_size == 74
        assert refs[0].url.endswith("/aaa")

    def test_discover_no_name(self):
        from autoswe.attachments import azure as az

        relations = [{"rel": "AttachedFile", "url": "https://x/a",
                     "attributes": {"resourceSize": 10}}]
        refs = az.discover_azure_attachments(relations)
        assert refs[0].name is None

    def test_discover_empty(self):
        from autoswe.attachments import azure as az

        assert az.discover_azure_attachments([]) == []
        assert az.discover_azure_attachments(None) == []

    def test_download_azure_uses_basic_auth(self, monkeypatch):
        import base64

        from autoswe.attachments import azure as az

        captured = {}

        def fake_download(url, *, max_bytes, headers=None, opener=None, allowed_hosts=None):
            captured.update(headers or {})
            return b"bytestuff"

        monkeypatch.setattr(
            az.downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(az.downloads, "download_bytes", fake_download)
        data = az.download_azure_attachment(
            "https://dev.azure.com/org/proj/_apis/wit/attachments/aaa", "mypat", max_bytes=100,
        )
        assert data == b"bytestuff"
        expected = "Basic " + base64.b64encode(b":mypat").decode()
        assert captured["Authorization"] == expected

    def test_download_azure_rejects_non_azure_and_http_urls(self):
        from autoswe.attachments import azure as az
        from autoswe.attachments import downloads

        class ExplodingOpener:
            def open(self, req, timeout=None):
                raise AssertionError("opener must not be called for rejected URL")

        with pytest.raises(downloads.DownloadError) as exc:
            az.download_azure_attachment(
                "https://evil.example/steal", "mypat", max_bytes=100, opener=ExplodingOpener(),
            )
        assert exc.value.code == "blocked_host"

        with pytest.raises(downloads.DownloadError) as exc:
            az.download_azure_attachment(
                "https://evilvisualstudio.com/steal", "mypat", max_bytes=100, opener=ExplodingOpener(),
            )
        assert exc.value.code == "blocked_host"

        with pytest.raises(downloads.DownloadError) as exc:
            az.download_azure_attachment(
                "http://dev.azure.com/org/proj/_apis/wit/attachments/aaa",
                "mypat", max_bytes=100, opener=ExplodingOpener(),
            )
        assert exc.value.code == "bad_scheme"

        hosts = az.build_azure_allowed_hosts(["ADO.Internal.Example."])
        assert "dev.azure.com" in hosts
        assert "ado.internal.example" in hosts


# ============================================================================
# End-to-end ingest (provider-agnostic temp-dir lifecycle + caps)
# ============================================================================

class _StubTracker:
    """A minimal tracker: provides list_workitem_attachments for azure."""

    provider = "github"

    def __init__(self, refs=None):
        self.refs = refs or []

    def list_workitem_attachments(self, issue_number):
        return self.refs


class TestIngestGithub:
    def test_ingest_stores_to_temp_dir(self, monkeypatch, tmp_path):
        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        monkeypatch.setattr(
            gh.downloads, "download_bytes",
            lambda url, **k: png,
        )

        body = f"see {_ASSET_URL}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [], {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is not None
        assert set_.items, "expected at least one attachment"
        a = set_.items[0]
        assert a.path.parent == set_.dir
        assert a.path.read_bytes() == png
        assert a.content_type == "image/png"
        # temp dir lives outside the worktree (tmp dir based)
        assert set_.dir.name.startswith("autoswe-attach-")
        set_.remove()
        assert not set_.dir.exists()

    def test_ingest_three_assets_one_body_single_html_refetch(self, monkeypatch):
        """End-to-end (review round MEDIUM): three embedded-image assets in one
        issue body on a private repo (Mechanism A 404s) trigger exactly ONE
        ``fetch_html_body`` — the ingest run threads a body cache through."""
        from autoswe.attachments import downloads, ingest
        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        u3 = "https://github.com/user-attachments/assets/33333333-4444-5555-6666-777777777777"
        urls = [_ASSET_URL, _ASSET_URL2, u3]

        def fake_download(url, *, max_bytes, headers=None, opener=None):
            if url.startswith("https://private-user-images."):
                return png
            raise downloads.DownloadError(url, "http_404", "HTTP 404")  # private repo

        signed_html = "<p>" + "".join(
            f'<img src="https://private-user-images.githubusercontent.com/1/555-'
            f'{u.rsplit("/", 1)[-1]}.png?jwt=tok" />'
            for u in urls
        ) + "</p>"
        html_calls = []

        def counting_fetch(*a, **k):
            html_calls.append(a)
            return signed_html

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        monkeypatch.setattr(gh, "fetch_html_body", counting_fetch)

        body = "".join(f'![img{n}.png]({u})\n' for n, u in enumerate(urls))
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [], {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        try:
            assert set_ is not None
            assert len(set_.items) == 3
            assert len(html_calls) == 1, (
                f"expected 1 html+json refetch for 3 assets in one body, got {len(html_calls)}"
            )
        finally:
            if set_ is not None:
                set_.remove()

    def test_ingest_disabled_returns_none(self):
        from autoswe.attachments import ingest

        body = f"see {_ASSET_URL}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": False},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is None

    def test_ingest_no_attachments_returns_none(self, monkeypatch):
        from autoswe.attachments import ingest

        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, "no attachments", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is None

    def test_ingest_best_effort_failure_no_task_failure(self, monkeypatch):
        """A failing download warns + skips; the task is not failed."""
        from autoswe.attachments import downloads, ingest
        from autoswe.attachments import github as gh

        def fake_download(url, **k):
            raise downloads.DownloadError(url, "http_500", "server error")

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        body = f"see {_ASSET_URL}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        # No exception raised; empty result (nothing ingested).
        assert set_ is None

    def test_ingest_per_file_cap_enforced(self):
        """The per-file cap is enforced *while streaming* inside
        ``download_bytes`` (which raises ``too_large`` and never returns
        oversize data); the ingest warns + skips. Driven end-to-end through
        the opener seam with the real download path — no monkeypatch."""
        from autoswe.attachments import ingest

        class BigResp:
            """A response that streams 300 bytes in one read, then EOF."""

            def __init__(self):
                self._remaining = b"\x00" * 300

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=None):
                chunk, self._remaining = self._remaining, b""
                return chunk

        class BigOpener:
            def open(self, req, timeout=None):
                return BigResp()

        body = f"see {_ASSET_URL}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True, "ATTACHMENT_MAX_SIZE_BYTES": 100},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
            opener=BigOpener(),
        )
        # 300 streamed bytes > the 100-byte cap: download_bytes raises
        # too_large, ingest skips the asset, nothing is ingested.
        assert set_ is None

    def test_ingest_total_cap_enforced(self, monkeypatch):
        """Two attachments each under the per-file cap, but whose combined
        size exceeds ``attachment_max_total_bytes`` — the first lands, the
        second is skipped (issue #290 verification)."""
        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        # Distinct payloads so dedupe / sniffing can't confuse the two.
        a1 = b"a1" * 100   # 200 B
        a2 = b"b2" * 100   # 200 B

        def fake_download(url, **k):
            return a2 if url == _ASSET_URL2 else a1

        monkeypatch.setattr(gh.downloads, "download_bytes", fake_download)
        body = f"{_ASSET_URL} and {_ASSET_URL2}"
        # per-file cap is generous (400 B); total cap 300 B -> the second
        # (total would hit 400) is skipped, only the first is stored.
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True,
             "ATTACHMENT_MAX_SIZE_BYTES": 400,
             "ATTACHMENT_MAX_TOTAL_BYTES": 300},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is not None
        assert len(set_.items) == 1
        assert set_.items[0].path.read_bytes() == a1
        assert set_.total_bytes == 200
        set_.remove()

    def test_ingest_unexpected_error_removes_temp_dir(self, monkeypatch, tmp_path):
        """A disk-full / permission error while writing an attachment must not
        leak the temp dir: the failed asset is skipped, the (now empty) temp
        dir is removed, and the function returns ``None``. Regression for the
        re-review finding that a ``write_bytes`` failure mid-ingest used to
        propagate to the dispatch wrapper's blanket ``except`` — which returned
        ``None`` with no ``AttachmentSet`` — leaving ``dest_dir`` behind until
        the 24 h stale sweep.
        """
        import tempfile

        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        # Capture the temp dir the ingest layer creates so we can assert on it.
        created: dict = {}

        def fake_mkdtemp(*a, **k):
            d = tmp_path / "autoswe-attach-fail"
            d.mkdir()
            created["dir"] = d
            return str(d)

        monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
        monkeypatch.setattr(
            gh.downloads, "download_bytes",
            lambda url, **k: b"a1" * 100,
        )
        # The write inside ``_store`` fails with an OSError (ENOSPC model):
        # the first ``write_bytes`` succeeds, the second raises. The per-asset
        # ``except OSError`` guard skips the failed asset and keeps going.
        real_store = ingest._store
        calls = {"n": 0}

        def fake_store(data, dest_dir, *a, **k):
            calls["n"] += 1
            if calls["n"] == 2:
                # Simulate a disk-full write failure inside the store step.
                raise OSError("No space left on device")
            return real_store(data, dest_dir, *a, **k)

        monkeypatch.setattr(ingest, "_store", fake_store)

        body = f"{_ASSET_URL} and {_ASSET_URL2}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True,
             "ATTACHMENT_MAX_SIZE_BYTES": 400,
             "ATTACHMENT_MAX_TOTAL_BYTES": 100000},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        # One asset stored, the disk-full one skipped — still best-effort.
        assert set_ is not None
        assert len(set_.items) == 1
        assert set_.items[0].path.read_bytes() == b"a1" * 100
        # No leaked temp dir beyond the surviving set's dir.
        assert created["dir"].exists()
        set_.remove()
        assert not created["dir"].exists()

    def test_ingest_write_failure_aborts_and_removes_temp_dir(self, monkeypatch, tmp_path):
        """A failure that escapes the per-attachment guards (a non-OSError
        raised mid-ingest) must not leak the temp dir either: the outer
        cleanup removes ``dest_dir`` and returns ``None``. This is the exact
        path the re-review flagged — before the fix, the temp dir was left
        behind until the 24 h stale sweep.
        """
        import tempfile

        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        created: dict = {}

        def fake_mkdtemp(*a, **k):
            d = tmp_path / "autoswe-attach-abort"
            d.mkdir()
            created["dir"] = d
            return str(d)

        monkeypatch.setattr(tempfile, "mkdtemp", fake_mkdtemp)
        monkeypatch.setattr(
            gh.downloads, "download_bytes",
            lambda url, **k: b"a1" * 100,
        )
        # The first ``_store`` succeeds; the second raises a *non-OSError*, so
        # it is not caught by the per-asset ``except OSError`` guard and
        # reaches the outer cleanup path.
        real_store = ingest._store
        calls = {"n": 0}

        def fake_store(*a, **k):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("unexpected mid-ingest failure")
            return real_store(*a, **k)

        monkeypatch.setattr(ingest, "_store", fake_store)

        body = f"{_ASSET_URL} and {_ASSET_URL2}"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True,
             "ATTACHMENT_MAX_SIZE_BYTES": 400,
             "ATTACHMENT_MAX_TOTAL_BYTES": 100000},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        # Best-effort: the escaped failure returns ``None`` (never raises).
        assert set_ is None
        # The temp dir was created and is gone after the call returns.
        assert created["dir"] is not None
        assert not created["dir"].exists()


class TestIngestAzure:
    def test_ingest_azure_stores(self, monkeypatch):
        from autoswe.attachments import azure as az
        from autoswe.attachments import ingest

        csv = b"id,name\n1,foo\n"
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: csv)

        refs = [{"url": "https://dev.azure.com/o/p/_apis/wit/attachments/aaa",
                 "name": "data.csv", "resource_size": 14}]
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 218, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        assert set_ is not None
        assert len(set_.items) == 1
        a = set_.items[0]
        assert a.name == "data.csv"
        assert a.path.read_bytes() == csv
        assert a.provider == "azure"
        set_.remove()

    def test_ingest_azure_no_name_sniffs(self, monkeypatch):
        from autoswe.attachments import azure as az
        from autoswe.attachments import ingest

        csv = b"id,name\n1,foo\n"
        monkeypatch.setattr(
            az.downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: csv)

        refs = [{"url": "https://dev.azure.com/o/p/_apis/wit/attachments/aaa",
                 "name": None, "resource_size": 14}]
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        assert set_ is not None
        # No provider name -> sniff -> .txt
        assert set_.items[0].name.endswith(".txt")
        set_.remove()

    def test_github_alt_used_only_when_filename_like(self, monkeypatch):
        """Design doc §3: a GitHub markdown alt is used as the on-disk name
        only when it *looks* like a filename; prose alts fall through to
        magic-byte sniffing (never used verbatim as a filename)."""
        from autoswe.attachments import github as gh
        from autoswe.attachments import ingest

        csv = b"col1,col2\n1,2\n"
        monkeypatch.setattr(gh.downloads, "download_bytes", lambda url, **k: csv)

        # Prose alt: "the failing input" must NOT become the filename.
        body = f"![the failing input]({_ASSET_URL})"
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, body, [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is not None
        assert set_.items[0].name == "attachment-1.txt"
        assert "/" not in set_.items[0].name
        set_.remove()

        # Filename-like alt is preferred verbatim.
        set_ = ingest.ingest_task_attachments(
            _StubTracker(), 1, f"![failing-input.csv]({_ASSET_URL2})", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "github", "owner": "o", "repo": "r", "pat": "t"},
        )
        assert set_ is not None
        assert set_.items[0].name == "failing-input.csv"
        set_.remove()

    def test_ingest_content_type_resolution(self, monkeypatch):
        """Manifest content type: sniff wins for binary; the on-disk
        extension map is preferred only when the sniff is generic text."""
        from autoswe.attachments import azure as az
        from autoswe.attachments import ingest

        csv = b"id,name\n1,foo\n"
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: csv)
        refs = [{"url": "https://dev.azure.com/org/proj/_apis/wit/attachments/aaa", "name": "data.csv", "resource_size": 14}]
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        # data.csv is genuinely text -> the .csv extension type is preferred.
        assert set_.items[0].content_type == "text/csv"
        set_.remove()

        # Same name, PNG bytes: the magic-byte sniff must win over the name.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: png)
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        assert set_.items[0].name == "data.csv"
        assert set_.items[0].content_type == "image/png"
        set_.remove()

        # Same name, unknown binary bytes: the extension map must NOT override
        # the "bin" sniff — a binary blob named data.csv is octet-stream, not
        # text/csv (round-4 MEDIUM).
        unknown_bin = b"\x00\x01\x02\xff\xfe\x00\x89\x99"
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: unknown_bin)
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        assert set_.items[0].name == "data.csv"
        assert set_.items[0].content_type == "application/octet-stream"
        set_.remove()

        # Extensionless text: no extension to trust, so the ``txt`` sniff
        # (text/plain) is reported rather than an empty content type.
        monkeypatch.setattr(az.downloads, "download_bytes", lambda url, **k: b"readme")
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=[{"url": "https://dev.azure.com/org/proj/_apis/wit/attachments/bbb", "name": "README",
                                "resource_size": 6}]), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
        )
        assert set_.items[0].content_type == "text/plain"
        set_.remove()

    def test_ingest_azure_file_scheme_relation_skipped(self):
        """MEDIUM (scheme allowlist): an ``AttachedFile`` relation carrying a
        non-http(s) URL (``file://``) must surface as a skipped asset — never
        downloaded, never a manifest entry — while the well-formed https
        relation alongside it lands normally. Driven through the real
        download path (opener seam only); the opener asserts nothing
        non-https is ever opened."""
        from autoswe.attachments import ingest

        csv = b"id\n1\n"

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, _n=None):
                data, self._payload = self._payload, b""
                return data

            _payload = csv

        class HttpsOnlyOpener:
            def open(self, req, timeout=None):
                assert req.full_url.startswith("https://"), req.full_url
                return Resp()

        refs = [
            {"url": "file:///etc/passwd", "name": "passwd.csv"},
            {"url": "https://dev.azure.com/org/proj/_apis/wit/attachments/aaa", "name": "data.csv"},
        ]
        set_ = ingest.ingest_task_attachments(
            _StubTracker(refs=refs), 1, "", [],
            {"ATTACHMENTS_ENABLED": True},
            {"provider": "azure", "pat": "p"},
            opener=HttpsOnlyOpener(),
        )
        assert set_ is not None
        assert [a.name for a in set_.items] == ["data.csv"]
        set_.remove()


# ============================================================================
# Manifest + prompt injection
# ============================================================================

class TestManifest:
    def test_render_manifest_empty(self):
        from autoswe.attachments.models import AttachmentSet, render_manifest

        assert render_manifest(None) == ""
        assert render_manifest(AttachmentSet(dir=None)) == ""

    def test_render_manifest_block(self, tmp_path):
        from autoswe.attachments.models import Attachment, AttachmentSet, render_manifest

        p = tmp_path / "autoswe-attach-x"
        p.mkdir()
        f = p / "data.csv"
        f.write_bytes(b"x,y\n1,2\n")
        att = AttachmentSet(dir=p, items=[Attachment(
            path=f, name="data.csv", content_type="text/csv", size_bytes=6,
        )])
        block = render_manifest(att)
        assert block.startswith("Attached files available locally (temp dir, read-only):")
        assert str(f) in block
        assert "(text/csv, 6 bytes)" in block

    def test_plan_prompt_includes_manifest(self, tmp_path):
        from autoswe.attachments.models import Attachment, AttachmentSet
        from autoswe.harness.prompts import build_plan_prompt

        p = tmp_path / "autoswe-attach-test"
        p.mkdir()
        f = p / "failing-input.csv"
        f.write_bytes(b"a,b\n1,2\n")
        att = AttachmentSet(dir=p, items=[Attachment(
            path=f, name="failing-input.csv", content_type="text/csv", size_bytes=6,
        )])

        task = {
            "owner": "o", "repo": "r", "issue_number": 1, "title": "t",
            "body": "body text", "plan_file_path": None,
            "_attachment_set": att,
        }
        prompt = build_plan_prompt(
            task, comments=[], repo_cfg={"owner": "o", "repo": "r", "token": ""},
        )
        assert "Attached files available locally" in prompt
        assert str(f) in prompt
        assert "(text/csv, 6 bytes)" in prompt

    def test_fix_prompt_includes_manifest(self, tmp_path):
        from autoswe.attachments.models import Attachment, AttachmentSet
        from autoswe.harness.prompts import build_fix_prompt

        p = tmp_path / "autoswe-attach-test2"
        p.mkdir()
        f = p / "log.txt"
        f.write_bytes(b"line1\n")
        att = AttachmentSet(dir=p, items=[Attachment(
            path=f, name="log.txt", content_type="text/plain", size_bytes=6,
        )])

        task = {
            "owner": "o", "repo": "r", "issue_number": 1, "title": "t",
            "body": "body", "plan_file_path": None, "_attachment_set": att,
        }
        prompt = build_fix_prompt(
            task, repo_root=None, comments=[], repo_cfg={"owner": "o", "repo": "r"},
        )
        assert "Attached files available locally" in prompt
        assert str(f) in prompt

    def test_review_prompt_includes_manifest(self, tmp_path):
        from autoswe.attachments.models import Attachment, AttachmentSet
        from autoswe.harness.prompts import build_review_prompt

        p = tmp_path / "autoswe-attach-test3"
        p.mkdir()
        f = p / "crash.log"
        f.write_bytes(b"boom\n")
        att = AttachmentSet(dir=p, items=[Attachment(
            path=f, name="crash.log", content_type="text/plain", size_bytes=5,
        )])

        task = {
            "owner": "o", "repo": "r", "issue_number": 1, "title": "t",
            "body": "body", "plan_file_path": None, "_attachment_set": att,
        }
        prompt = build_review_prompt(
            task, repo_root=None, comments=[],
            repo_cfg={"owner": "o", "repo": "r"},
        )
        assert "Attached files available locally" in prompt
        assert str(f) in prompt
        assert "(text/plain, 5 bytes)" in prompt

    def test_prompt_without_attachments_has_no_block(self, monkeypatch):
        from autoswe.harness.prompts import build_plan_prompt

        task = {
            "owner": "o", "repo": "r", "issue_number": 1, "title": "t",
            "body": "body", "plan_file_path": None,
        }
        prompt = build_plan_prompt(
            task, comments=[], repo_cfg={"owner": "o", "repo": "r", "token": ""},
        )
        assert "Attached files available locally" not in prompt


# ============================================================================
# Stale-dir sweep
# ============================================================================

class TestStaleSweep:
    def test_sweep_removes_old_autoswe_dirs(self, tmp_path):
        from autoswe.attachments.ingest import sweep_stale_dirs

        old = tmp_path / "autoswe-attach-old"
        old.mkdir()
        (old / "a.txt").write_text("x")
        recent = tmp_path / "autoswe-attach-new"
        recent.mkdir()
        other = tmp_path / "not-autoswe-old"
        other.mkdir()
        now = time.time()
        old_time = now - 48 * 3600

        import os

        os.utime(old, (old_time, old_time))
        os.utime(other, (old_time, old_time))

        removed = sweep_stale_dirs(root=str(tmp_path), stale_seconds=24 * 3600, now=now)
        assert removed == 1
        assert not old.exists()
        assert recent.exists()  # fresh, kept
        assert other.exists()  # wrong prefix, kept

    def test_sweep_no_match(self, tmp_path):
        from autoswe.attachments.ingest import sweep_stale_dirs

        # No autoswe dirs at all.
        assert sweep_stale_dirs(root=str(tmp_path)) == 0

    def test_sweep_missing_root(self, tmp_path):
        from autoswe.attachments.ingest import sweep_stale_dirs

        assert sweep_stale_dirs(root=str(tmp_path / "nope")) == 0


# ============================================================================
# Dispatch wiring: temp dir created during the handler run, removed in the
# _dispatch_task finally (issue #290 cleanup lifecycle through the loop seam)
# ============================================================================

class _FakeProgress:
    """ProgressComment stand-in: no comment posted; callables no-op."""

    comment_id = None

    def __init__(self, *a, **k):
        pass

    def __call__(self, body):
        pass

    def create(self, body):
        return None

    def adopt(self, cid, body):
        pass

    def update(self, body):
        pass

    def finalize(self, body):
        pass

    def drain(self):
        pass

    def freeze(self):
        pass


class TestDispatchAttachmentLifecycle:
    def _stub_dispatch_env(self, monkeypatch, tmp_path, tracker, seen):
        """Stub everything _dispatch_task touches except the attachment seam.

        *seen* records, during the handler run, the temp dirs matching the
        autoswe-attach-* prefix present in the OS temp dir.
        """
        import tempfile
        from pathlib import Path

        import autoswe.orch.loop as loop_mod

        monkeypatch.setattr(loop_mod, "RUNNING_DIR", tmp_path / "running")
        monkeypatch.setattr(loop_mod, "LOGS_DIR", tmp_path / "logs")
        monkeypatch.setattr(loop_mod, "init_issue_logger", lambda *a, **k: None)
        monkeypatch.setattr(loop_mod, "remove_issue_logger", lambda *a, **k: None)
        monkeypatch.setattr(loop_mod, "ProgressComment", _FakeProgress)
        monkeypatch.setattr(loop_mod, "emit", lambda *a, **k: ())
        monkeypatch.setattr(loop_mod, "apply_effect", lambda *a, **k: None)
        monkeypatch.setattr(loop_mod, "record_bot_comment_id", lambda *a, **k: None)

        def fake_run(action, world, progress_callback=None, attachments=None):
            d = Path(tempfile.gettempdir())
            now = {p for p in d.iterdir()
                   if p.name.startswith("autoswe-attach-") and p.is_dir()}
            before = set(seen.get("before", ()))
            seen["during"] = [p for p in now if p not in before]
            seen["attachments_arg"] = attachments
            return None

        monkeypatch.setattr(loop_mod, "run", fake_run)
        return loop_mod

    def test_dispatch_ingests_and_removes_temp_dir_on_success(self, monkeypatch, tmp_path):
        """Agent-phase dispatch creates the autoswe-attach-* temp dir during the
        handler run and the loop's finally removes it after dispatch returns."""
        import tempfile
        from pathlib import Path

        from autoswe.attachments import github as gh
        from autoswe.orch.types import Action, ApiState, TaskState, World
        from autoswe.providers.base import NormalizedIssue

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        # A single asset in the issue body -> exactly one attachment.
        monkeypatch.setattr(gh.downloads, "download_bytes", lambda url, **k: png)

        issue = NormalizedIssue(number=1, title="t", body=f"see {_ASSET_URL}",
                                owner="o", repo="r")
        api = ApiState(issue=issue, comments=())
        task = TaskState(
            slug="gh:o_r_1", owner="o", repo="r", issue_number=1, title="t",
            body=f"see {_ASSET_URL}", status="pending", plan_branch=None,
            base_branch="main", attempt_count=0, first_dispatched_at=None,
            last_dispatched_command=None, last_dispatched_command_id=None,
            last_consumed_reply_id=None, session_id=None, pr_number=None,
            guard_blocked=False, gh_closed=False, pending_command=None,
            pending_guidance=None, pending_user_reply=None, provider="github",
        )
        world = World(api=api, task=task, cfg={"ATTACHMENTS_ENABLED": True},
                      repo_cfg={"provider": "github", "owner": "o", "repo": "r",
                                "pat": "t"})

        class _Tracker:
            def set_status(self, num, status): pass
            def post_comment(self, num, body): return None

        seen = {}
        loop_mod = self._stub_dispatch_env(monkeypatch, tmp_path, _Tracker(), seen)

        pt = loop_mod.PollTask(slug="gh:o_r_1", task_state=task, world=world)
        queue = {"gh:o_r_1": {"autoswe_status": "pending"}}
        action = Action(kind="fix", slug="gh:o_r_1")

        # Baseline: dirs already present before this dispatch (never ours).
        d = Path(tempfile.gettempdir())
        seen["before"] = {p for p in d.iterdir()
                          if p.name.startswith("autoswe-attach-") and p.is_dir()}

        loop_mod._dispatch_task(pt, action, _Tracker(),
                                world.repo_cfg, "github", world.cfg, queue,
                                "2026-01-01T00:00:00Z")

        assert seen["during"], "expected the temp dir to exist during the handler run"
        for p in seen["during"]:
            assert not p.exists(), f"temp dir not removed by finally: {p}"

    def test_dispatch_no_ingest_for_non_agent_action(self, monkeypatch, tmp_path):
        """Non-agent actions (e.g. skip) do not ingest attachments at all."""
        import tempfile
        from pathlib import Path

        from autoswe.orch.types import Action, ApiState, TaskState, World
        from autoswe.providers.base import NormalizedIssue

        issue = NormalizedIssue(number=1, title="t", body=f"see {_ASSET_URL}",
                                owner="o", repo="r")
        api = ApiState(issue=issue, comments=())
        task = TaskState(
            slug="gh:o_r_1", owner="o", repo="r", issue_number=1, title="t",
            body=f"see {_ASSET_URL}", status="pending", plan_branch=None,
            base_branch="main", attempt_count=0, first_dispatched_at=None,
            last_dispatched_command=None, last_dispatched_command_id=None,
            last_consumed_reply_id=None, session_id=None, pr_number=None,
            guard_blocked=False, gh_closed=False, pending_command=None,
            pending_guidance=None, pending_user_reply=None, provider="github",
        )
        world = World(api=api, task=task, cfg={"ATTACHMENTS_ENABLED": True},
                      repo_cfg={"provider": "github", "owner": "o", "repo": "r",
                                "pat": "t"})

        class _Tracker:
            def set_status(self, num, status): pass
            def post_comment(self, num, body): return None

        seen = {}
        loop_mod = self._stub_dispatch_env(monkeypatch, tmp_path, _Tracker(), seen)

        pt = loop_mod.PollTask(slug="gh:o_r_1", task_state=task, world=world)
        queue = {"gh:o_r_1": {"autoswe_status": "pending"}}
        action = Action(kind="skip", slug="gh:o_r_1")

        d = Path(tempfile.gettempdir())
        seen["before"] = {p for p in d.iterdir()
                          if p.name.startswith("autoswe-attach-") and p.is_dir()}

        loop_mod._dispatch_task(pt, action, _Tracker(),
                                world.repo_cfg, "github", world.cfg, queue,
                                "2026-01-01T00:00:00Z")

        assert seen["attachments_arg"] is None
        # No new temp dir was created for a non-agent action.
        assert seen["during"] == []

    # ------------------------------------------------------------------
    # F-1: comment-embedded attachments are still discovered when the poll
    # adapter skipped the comment fetch (``comments == []``) — the ingest
    # wrapper falls back to ``tracker.fetch_comments``.
    # ------------------------------------------------------------------

    class _Comment:
        """Minimal comment shape: the ingest reads ``.body`` via getattr."""
        def __init__(self, body):
            self.id = 1
            self.body = body

    def test_ingest_falls_back_to_fetch_comments_when_empty(self, monkeypatch):
        """GitHub provider + empty comment list -> the ingest wrapper falls
        back to ``tracker.fetch_comments`` so comment-embedded attachments are
        still discovered (Requirement 1)."""
        import autoswe.orch.loop as loop_mod
        from autoswe.attachments import github as gh

        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        # The asset lives in a *comment*, not the body.
        monkeypatch.setattr(gh.downloads, "download_bytes", lambda url, **k: png)

        class _Tracker:
            def __init__(self):
                self.fetch_comments_calls = []

            def fetch_comments(self, issue_number):
                self.fetch_comments_calls.append(issue_number)
                return [self._comment]

        tracker = _Tracker()
        tracker._comment = self._Comment(f"see {_ASSET_URL}")

        # comments_fetched=False models the steady-state poll that skipped
        # the comment fetch (the gap F-1 closes).
        result = loop_mod._ingest_task_attachments(
            tracker, {"provider": "github", "owner": "o", "repo": "r",
                      "pat": "t"}, 1, "no assets in body", [],
            {"ATTACHMENTS_ENABLED": True},
            comments_fetched=False,
        )
        # Fallback was invoked and the comment-embedded asset was ingested.
        assert tracker.fetch_comments_calls == [1]
        assert result is not None
        assert len(result.items) == 1
        if result is not None:
            result.remove()

    def test_ingest_no_fallback_when_comments_fetched_empty(self, monkeypatch):
        """When the poll *did* fetch comments and the list is genuinely empty
        (``comments_fetched=True``), no redundant ``fetch_comments`` fallback
        is issued — the empty list is authoritative."""
        import autoswe.orch.loop as loop_mod

        class _Tracker:
            def fetch_comments(self, issue_number):
                raise AssertionError("fallback should not run when comments already fetched")

        tracker = _Tracker()
        result = loop_mod._ingest_task_attachments(
            tracker, {"provider": "github", "owner": "o", "repo": "r",
                      "pat": "t"}, 1, "no assets", [],
            {"ATTACHMENTS_ENABLED": True},
            comments_fetched=True,
        )
        assert result is None  # no asset anywhere, and no fallback attempted

    def test_ingest_no_fallback_when_comments_present(self, monkeypatch):
        """When the poll already fetched comments (non-empty list), no
        redundant ``fetch_comments`` fallback is issued."""
        import autoswe.orch.loop as loop_mod
        from autoswe.attachments import github as gh

        monkeypatch.setattr(gh.downloads, "download_bytes",
                            lambda url, **k: b"x" * 8)

        class _Tracker:
            def fetch_comments(self, issue_number):
                raise AssertionError("fallback should not run when comments present")

        tracker = _Tracker()
        result = loop_mod._ingest_task_attachments(
            tracker, {"provider": "github", "owner": "o", "repo": "r",
                      "pat": "t"}, 1, f"see {_ASSET_URL}",
            [self._Comment("no asset here")],
            {"ATTACHMENTS_ENABLED": True},
            comments_fetched=True,
        )
        # Body-embedded asset ingested without touching fetch_comments.
        assert result is not None
        assert len(result.items) == 1
        if result is not None:
            result.remove()

    def test_ingest_fallback_failure_is_best_effort(self, monkeypatch):
        """A ``fetch_comments`` failure in the fallback is swallowed (best
        effort) — ingestion continues on the body alone and returns without
        raising."""
        import autoswe.orch.loop as loop_mod

        class _Tracker:
            def fetch_comments(self, issue_number):
                raise RuntimeError("network down")

        tracker = _Tracker()
        # No asset anywhere -> None; the key is that it does not raise.
        result = loop_mod._ingest_task_attachments(
            tracker, {"provider": "github", "owner": "o", "repo": "r",
                      "pat": "t"}, 1, "no assets", [],
            {"ATTACHMENTS_ENABLED": True},
        )
        assert result is None

    def test_ingest_no_fallback_for_azure(self, monkeypatch):
        """The comment fallback is GitHub-only: Azure discovery reads the
        relations cache, not comments, so an empty comment list is left
        alone (no ``fetch_comments`` call)."""
        import autoswe.orch.loop as loop_mod
        from autoswe.attachments import azure as az

        csv = b"a,b\n1,2\n"
        monkeypatch.setattr(
            az.downloads.socket, "getaddrinfo",
            lambda host, port, type=0: [(2, 1, 6, "", ("93.184.216.34", port))],
        )
        monkeypatch.setattr(az.downloads, "download_bytes",
                            lambda url, **k: csv)

        class _Tracker:
            def fetch_comments(self, issue_number):
                raise AssertionError("Azure should not fall back to fetch_comments")

            def list_workitem_attachments(self, issue_number):
                return [{"url": "https://dev.azure.com/o/p/_apis/wit/attachments/att",
                         "name": "data.csv", "resource_size": 7}]

        tracker = _Tracker()
        result = loop_mod._ingest_task_attachments(
            tracker, {"provider": "azure", "owner": "o", "repo": "r",
                      "pat": "t"}, 1, "body", [],
            {"ATTACHMENTS_ENABLED": True},
        )
        # Azure attachment discovered from the relations seam, not comments.
        assert result is not None
        assert len(result.items) == 1
        if result is not None:
            result.remove()


# ============================================================================
# Config resolution
# ============================================================================

class TestConfig:
    def test_defaults(self):
        from autoswe.attachments.ingest import (
            DEFAULT_MAX_SIZE_BYTES,
            DEFAULT_MAX_TOTAL_BYTES,
            resolve_attachment_cfg,
        )

        acfg = resolve_attachment_cfg({}, {})
        assert acfg["enabled"] is True
        assert acfg["max_size_bytes"] == DEFAULT_MAX_SIZE_BYTES
        assert acfg["max_total_bytes"] == DEFAULT_MAX_TOTAL_BYTES

    def test_env_values(self):
        from autoswe.attachments.ingest import resolve_attachment_cfg

        acfg = resolve_attachment_cfg(
            {"ATTACHMENTS_ENABLED": False,
             "ATTACHMENT_MAX_SIZE_BYTES": 123,
             "ATTACHMENT_MAX_TOTAL_BYTES": 456},
            {},
        )
        assert acfg["enabled"] is False
        assert acfg["max_size_bytes"] == 123
        assert acfg["max_total_bytes"] == 456

    def test_per_repo_override(self):
        from autoswe.attachments.ingest import resolve_attachment_cfg

        acfg = resolve_attachment_cfg(
            {"ATTACHMENTS_ENABLED": True, "ATTACHMENT_MAX_SIZE_BYTES": 100},
            {"attachments_enabled": False, "attachment_max_size_bytes": 200},
        )
        assert acfg["enabled"] is False
        assert acfg["max_size_bytes"] == 200
        # total not overridden -> global
        assert acfg["max_total_bytes"] == 25 * 1024 * 1024


# ============================================================================
# Provider seam
# ============================================================================

class TestProviderSeam:
    def test_github_tracker_no_attachments(self, fake_token):
        from autoswe.providers.github.tracker import GitHubTracker

        tracker = GitHubTracker({"owner": "o", "repo": "r", "token": fake_token})
        assert tracker.list_workitem_attachments(1) == []

    def test_azure_tracker_attachments(self, monkeypatch):
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        raw = {
            "id": 218,
            "relations": [
                {"rel": "AttachedFile",
                 "url": "https://dev.azure.com/o/p/_apis/wit/attachments/aaa",
                 "attributes": {"name": "data.csv", "resourceSize": 74}},
                {"rel": "ArtifactLink", "url": "https://x"},
            ],
        }
        calls = []

        def fake_ado_get(path, pat, max_retries=3):
            calls.append(path)
            return raw

        monkeypatch.setattr(az_tracker, "ado_get", fake_ado_get)
        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        refs = tracker.list_workitem_attachments(218)
        assert len(refs) == 1
        assert refs[0]["name"] == "data.csv"
        assert refs[0]["resource_size"] == 74
        assert refs[0]["url"].endswith("/aaa")
        # Cold start: exactly one $expand=all GET (the fallback path).
        assert len(calls) == 1

    def test_azure_tracker_reuses_relations_from_existing_fetch(self, monkeypatch):
        """MEDIUM #1: the tracker's existing $expand=all fetch (list_open_issues
        batch / fetch_issue) captures relations into the cache, so
        list_workitem_attachments serves them WITHOUT an extra API call."""
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        raw = {
            "id": 218,
            "fields": {"System.Title": "t", "System.State": "New"},
            "relations": [
                {"rel": "AttachedFile",
                 "url": "https://dev.azure.com/o/p/_apis/wit/attachments/aaa",
                 "attributes": {"name": "data.csv", "resourceSize": 74}},
                {"rel": "ArtifactLink", "url": "https://x"},
            ],
        }
        calls = []

        def fake_ado_get(path, pat, max_retries=3):
            calls.append(path)
            return raw

        monkeypatch.setattr(az_tracker, "ado_get", fake_ado_get)
        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})

        # Simulate the poll-time $expand=all fetch (fetch_issue) populating the
        # relations cache via the shared _to_normalized.
        tracker.fetch_issue(218)
        assert len(calls) == 1  # the one fetch during poll

        # list_workitem_attachments must reuse the cached relations — no
        # second GET.
        refs = tracker.list_workitem_attachments(218)
        assert len(refs) == 1
        assert refs[0]["name"] == "data.csv"
        assert refs[0]["url"].endswith("/aaa")
        assert len(calls) == 1, "expected zero extra API calls on cache hit"

    def test_azure_tracker_cache_hit_serves_empty_without_refetch(self, monkeypatch):
        """A fetched work item with no relations is served as [] from cache —
        not re-fetched (a cache hit on an empty list is still a hit)."""
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        calls = []

        def fake_ado_get(path, pat, max_retries=3):
            calls.append(path)
            return {"id": 5, "fields": {"System.Title": "t"}, "relations": []}

        monkeypatch.setattr(az_tracker, "ado_get", fake_ado_get)
        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        tracker.fetch_issue(5)      # one GET, populates cache with []
        assert tracker.list_workitem_attachments(5) == []
        assert len(calls) == 1      # no re-fetch on a hit

    def test_azure_tracker_no_relations(self, monkeypatch):
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        monkeypatch.setattr(az_tracker, "ado_get", lambda path, pat, max_retries=3: {"id": 1, "relations": []})
        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        assert tracker.list_workitem_attachments(1) == []

    def test_azure_tracker_fetch_failure_returns_empty(self, monkeypatch):
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        def boom(path, pat, max_retries=3):
            raise RuntimeError("network down")

        monkeypatch.setattr(az_tracker, "ado_get", boom)
        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        assert tracker.list_workitem_attachments(1) == []

    def test_azure_tracker_relations_cache_evicts_stale(self, monkeypatch):
        """F-3: the ``_relations_cache`` is bounded by age — entries older
        than ``_RELATIONS_CACHE_TTL`` are evicted on the next capture, so a
        long-running poller does not accumulate raw relations payloads.
        """
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        # Seed the cache with a fresh and a stale entry (bypassing the
        # timestamp that a real capture would set).
        now = time.time()
        tracker._relations_cache[100] = (now, [{"rel": "AttachedFile", "url": "u"}])
        tracker._relations_cache[200] = (
            now - (az_tracker._RELATIONS_CACHE_TTL + 1),
            [{"rel": "AttachedFile", "url": "u2"}],
        )

        # A fresh capture (via the shared _to_normalized path) evicts the
        # stale entry while keeping the fresh one.
        tracker._to_normalized({"id": 300, "fields": {}, "relations": []})

        assert 100 in tracker._relations_cache, "fresh entry kept"
        assert 200 not in tracker._relations_cache, "stale entry evicted"
        assert 300 in tracker._relations_cache, "new capture stored"

    def test_azure_tracker_relations_cache_evicts_all(self):
        """When every entry is stale, the eviction empties the cache."""
        from autoswe.providers.azure import tracker as az_tracker
        from autoswe.providers.azure.tracker import AzureTracker

        tracker = AzureTracker({"provider": "azure", "org": "o",
                                "project": "p", "repo": "r", "pat": "pat"})
        now = time.time()
        tracker._relations_cache[1] = (now - (az_tracker._RELATIONS_CACHE_TTL + 5), [])
        tracker._relations_cache[2] = (now - (az_tracker._RELATIONS_CACHE_TTL + 5), [])
        tracker._to_normalized({"id": 3, "fields": {}, "relations": []})
        assert tracker._relations_cache.keys() == {3}
