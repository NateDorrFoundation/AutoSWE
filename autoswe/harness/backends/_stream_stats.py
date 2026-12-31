"""Lightweight in-memory stdout stream telemetry for CLI backends.

Tracks byte counts, line counts, max single-line size (with event type /
toolName when JSON), and cumulative bytes grouped by top-level event ``type``
without retaining raw event payloads.  Used by Pi, Codex, and Antigravity to
emit a single compact diagnostic line when ``_MAX_STREAM_BYTES`` or the
``StreamReader`` per-line limit is tripped.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field


def _fmt_bytes(num_bytes: int) -> str:
    """Format byte count compactly (e.g. ``6.1MB``, ``42.0KB``, ``512B``)."""
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f}MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f}KB"
    return f"{num_bytes}B"


def _peek_event_meta(text: str) -> tuple[str, str]:
    """Best-effort extraction of top-level JSON ``type`` and ``toolName``."""
    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return "non_json", ""
    try:
        event = json.loads(stripped)
    except (ValueError, TypeError, RecursionError):
        return "invalid_json", ""
    if not isinstance(event, dict):
        return "non_object", ""
    raw_type = event.get("type") or event.get("event") or "unknown"
    etype = str(raw_type)[:40]
    if etype == "message_update":
        ame = event.get("assistantMessageEvent")
        if isinstance(ame, dict):
            sub_type = ame.get("type")
            if sub_type:
                etype = f"message_update.{sub_type}"[:48]
    raw_tool = event.get("toolName") or event.get("tool_name") or ""
    if not raw_tool and isinstance(event.get("item"), dict):
        raw_tool = event["item"].get("type") or ""
    tool_name = str(raw_tool)[:40] if raw_tool else ""
    return etype, tool_name


@dataclass
class StreamStats:
    """Per-run stdout accounting with zero raw-payload retention."""

    total_bytes: int = 0
    line_count: int = 0
    max_line_bytes: int = 0
    max_line_type: str = ""
    max_line_tool: str = ""
    bytes_by_type: dict[str, int] = field(default_factory=dict)
    lines_by_type: dict[str, int] = field(default_factory=dict)

    def record(self, raw_len: int, text: str) -> None:
        """Record one decoded stdout line of *raw_len* bytes."""
        self.total_bytes += raw_len
        self.line_count += 1
        etype, tool_name = _peek_event_meta(text)
        self.bytes_by_type[etype] = self.bytes_by_type.get(etype, 0) + raw_len
        self.lines_by_type[etype] = self.lines_by_type.get(etype, 0) + 1
        if raw_len > self.max_line_bytes:
            self.max_line_bytes = raw_len
            self.max_line_type = etype
            self.max_line_tool = tool_name

    def top_types_summary(self, limit: int = 3) -> str:
        """Return comma-separated ``type:size(NL)`` for the top *limit* event types."""
        if not self.bytes_by_type:
            return "none"
        ranked = sorted(
            self.bytes_by_type.items(), key=lambda kv: kv[1], reverse=True
        )[:limit]
        return ", ".join(
            f"{k}:{_fmt_bytes(v)}({self.lines_by_type.get(k, 0)}L)"
            for k, v in ranked
        )

    def summary(self) -> str:
        """Format a compact single-line summary for overflow or debug logs."""
        max_desc = f"{self.max_line_bytes}B"
        if self.max_line_type:
            max_desc += f" type={self.max_line_type}"
        if self.max_line_tool:
            max_desc += f" tool={self.max_line_tool}"
        return (
            f"lines={self.line_count}, max_line={max_desc}, "
            f"top_types={self.top_types_summary()}"
        )
