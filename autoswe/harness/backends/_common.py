"""Shared helpers for subprocess-shelling coding backends.

Centralizes small, identical utilities that ``antigravity.py``, ``pi.py``, and
``codex.py`` previously duplicated independently:

- MCP comment tool role mapping (``MCP_COMMENT_TOOL_KINDS``)
- Coercing JSON-string or dict tool-call arguments (``coerce_args``)
- Checking whether ``spec.mcp_servers`` enables ``autoswe_comment``
  (``mcp_comment_active``)
- Merging ``spec.cli_path`` and ``harness_cfg["cli_path"]``
  (``resolve_cli_path``)
- Wrapping Windows ``.cmd``/``.bat`` shims with ``cmd /c``
  (``resolve_windows_shim``)
- Throttled progress callbacks for streaming text deltas
  (``fire_delta_progress``)
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable

from autoswe.harness.backends.base import RunSpec

# Decoupled subprocess stream bounds shared by CLI backends (pi, codex,
# antigravity).  Each backend re-exports these as module-level ``_MAX_*``
# attributes so tests can monkeypatch per-backend limits.
MAX_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB per single JSONL line
MAX_STDERR_BYTES = 16 * 1024 * 1024  # 16 MiB retained stderr buffer
MAX_DELTA_CHARS = 2 * 1024 * 1024  # 2 MiB retained fallback delta buffer
MAX_STREAM_BYTES = 64 * 1024 * 1024  # 64 MiB total stdout wire-byte breaker

# The three autoswe_comment tools and the logical role each drives:
# post_plan / post_question set the RunResult already-posted flags;
# update_progress feeds the live progress callback.
MCP_COMMENT_TOOL_KINDS: tuple[tuple[str, str], ...] = (
    ("post_plan", "plan"),
    ("post_question", "question"),
    ("update_progress", "progress"),
)


def coerce_args(value) -> dict:
    """Coerce a tool-call arguments value into a dict.

    Accepts a dict directly or a JSON string that parses to a dict. Returns
    ``{}`` for anything else.
    """
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def mcp_comment_active(spec: RunSpec) -> bool:
    """True when ``spec.mcp_servers`` has a dict entry for ``autoswe_comment``."""
    servers = spec.mcp_servers or {}
    cfg = servers.get("autoswe_comment") if isinstance(servers, dict) else None
    return isinstance(cfg, dict)


def resolve_cli_path(spec: RunSpec, harness_cfg: dict) -> str:
    """Return the configured CLI path: ``spec.cli_path`` wins over ``harness_cfg['cli_path']``."""
    return str(spec.cli_path or harness_cfg.get("cli_path") or "").strip()


def resolve_windows_shim(path: str, *, require_nt: bool = True) -> tuple[str, list[str]]:
    """Wrap a Windows ``.cmd``/``.bat`` shim with ``cmd /c``.

    Returns ``(path, ["cmd", "/c"])`` when *path* ends with ``.cmd`` or
    ``.bat`` (case-insensitive) and (unless *require_nt* is False)
    ``os.name == "nt"``; otherwise ``(path, [])``.
    """
    if (not require_nt or os.name == "nt") and path.lower().endswith((".cmd", ".bat")):
        return path, ["cmd", "/c"]
    return path, []


def fire_delta_progress(
    delta_streamed: dict,
    delta_fired_at: dict,
    callback: Callable[[str], None] | None,
    key,
    delta: str,
    *,
    prefix: str = "",
    threshold: int = 80,
    max_chars: int = 120,
) -> None:
    """Fire a throttled progress callback for a streaming text delta.

    Fires on the first delta for *key* and again whenever the accumulated
    character count since the last fire is at least *threshold*.
    """
    if not callback or not delta:
        return
    streamed = delta_streamed.get(key, 0) + len(delta)
    delta_streamed[key] = streamed
    fired_at = delta_fired_at.get(key, -1)
    if fired_at < 0 or streamed - fired_at >= threshold:
        delta_fired_at[key] = streamed
        callback(f"{prefix}{delta[:max_chars]}")
