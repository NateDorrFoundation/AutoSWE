"""Unit tests for shared coding-backend helpers in autoswe.harness.backends._common."""
from __future__ import annotations

import autoswe.harness.backends._common as common_mod
from autoswe.harness.backends._common import (
    MCP_COMMENT_TOOL_KINDS,
    coerce_args,
    fire_delta_progress,
    mcp_comment_active,
    resolve_cli_path,
    resolve_windows_shim,
)
from autoswe.harness.backends.base import RunSpec


def _spec(**kwargs) -> RunSpec:
    kwargs.setdefault("prompt", "hi")
    kwargs.setdefault("cwd", "/tmp")
    return RunSpec(**kwargs)


def test_mcp_comment_tool_kinds():
    assert MCP_COMMENT_TOOL_KINDS == (
        ("post_plan", "plan"),
        ("post_question", "question"),
        ("update_progress", "progress"),
    )


def test_coerce_args():
    assert coerce_args({"body": "hello"}) == {"body": "hello"}
    assert coerce_args('{"body": "hello"}') == {"body": "hello"}
    assert coerce_args("[1, 2, 3]") == {}
    assert coerce_args("not json") == {}
    assert coerce_args(None) == {}
    assert coerce_args(42) == {}


def test_mcp_comment_active():
    assert mcp_comment_active(_spec(mcp_servers={"autoswe_comment": {}})) is True
    assert mcp_comment_active(_spec(mcp_servers={"autoswe_comment": {"env": {}}})) is True
    assert mcp_comment_active(_spec(mcp_servers={"other": {}})) is False
    assert mcp_comment_active(_spec(mcp_servers={"autoswe_comment": None})) is False
    assert mcp_comment_active(_spec(mcp_servers=None)) is False


def test_resolve_cli_path():
    assert resolve_cli_path(_spec(cli_path=" /bin/spec "), {"cli_path": "/bin/cfg"}) == "/bin/spec"
    assert resolve_cli_path(_spec(cli_path=None), {"cli_path": " /bin/cfg "}) == "/bin/cfg"
    assert resolve_cli_path(_spec(cli_path=""), {"cli_path": "/bin/cfg"}) == "/bin/cfg"
    assert resolve_cli_path(_spec(cli_path=None), {}) == ""


def test_resolve_windows_shim_nt(monkeypatch):
    monkeypatch.setattr(common_mod.os, "name", "nt")
    assert resolve_windows_shim(r"C:\tools\pi.cmd") == (r"C:\tools\pi.cmd", ["cmd", "/c"])
    assert resolve_windows_shim(r"C:\tools\PI.BAT") == (r"C:\tools\PI.BAT", ["cmd", "/c"])
    assert resolve_windows_shim(r"C:\tools\pi.exe") == (r"C:\tools\pi.exe", [])


def test_resolve_windows_shim_posix(monkeypatch):
    monkeypatch.setattr(common_mod.os, "name", "posix")
    assert resolve_windows_shim("/usr/local/bin/pi.cmd") == ("/usr/local/bin/pi.cmd", [])
    assert resolve_windows_shim("/usr/local/bin/pi.cmd", require_nt=False) == (
        "/usr/local/bin/pi.cmd",
        ["cmd", "/c"],
    )
    assert resolve_windows_shim("/usr/local/bin/pi") == ("/usr/local/bin/pi", [])


def test_fire_delta_progress_throttles_and_prefixes():
    streamed: dict = {}
    fired_at: dict = {}
    events: list[str] = []

    # First delta always fires.
    fire_delta_progress(streamed, fired_at, events.append, "k1", "hello", prefix="> ")
    assert events == ["> hello"]

    # Below threshold: suppressed.
    fire_delta_progress(streamed, fired_at, events.append, "k1", "x" * 79, prefix="> ")
    assert len(events) == 1

    # Reaches threshold (79 + 1 == 80): fires again, truncated to max_chars.
    fire_delta_progress(streamed, fired_at, events.append, "k1", "y" * 130, prefix="> ")
    assert len(events) == 2
    assert events[1] == "> " + "y" * 120

    # Separate key fires independently.
    fire_delta_progress(streamed, fired_at, events.append, "k2", "world", prefix="")
    assert events[2] == "world"

    # Empty delta or None callback are no-ops.
    fire_delta_progress(streamed, fired_at, None, "k1", "ignored")
    fire_delta_progress(streamed, fired_at, events.append, "k1", "")
    assert len(events) == 3
