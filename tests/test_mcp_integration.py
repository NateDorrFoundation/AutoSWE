"""Tests for MCP comment server integration in planner and coder."""

import sys
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from autoswe.harness.runner import RunResult


def _r(text, session_id="sess", subtype="success"):
    return RunResult(text, session_id, subtype)


def make_task(comment_id=12345, token="ghp_fake", session_id=None):
    return {
        "id": "o_r_1",
        "owner": "o",
        "repo": "r",
        "issue_number": 1,
        "title": "Test",
        "body": "/plan",
        "base_branch": "master",
        "session_id": session_id,
        "_token": token,
        "_comment_id": comment_id,
    }


FETCH_COMMENTS_PATCH = patch("autoswe.providers.github.api._fetch_comments", return_value=[])


# ---------------------------------------------------------------------------
# _build_mcp_servers helper
# ---------------------------------------------------------------------------

def test_build_mcp_servers_returns_config_with_comment_id():
    """_build_mcp_servers should return a config dict when comment_id is set."""
    from autoswe.harness.mcp_config import build_mcp_comment_server as _build_mcp_servers

    task = make_task(comment_id=12345)
    repo_cfg = {"provider": "github"}

    result = _build_mcp_servers(task, repo_cfg)

    assert result is not None
    assert "autoswe_comment" in result
    server = result["autoswe_comment"]
    assert server["command"] == sys.executable
    assert "-m" in server["args"]
    assert "mcp_servers.autoswe_comment_server" in server["args"]
    assert server["env"]["AUTOSWE_COMMENT_ID"] == "12345"
    assert server["env"]["AUTOSWE_PROVIDER"] == "github"
    assert server["env"]["AUTOSWE_OWNER"] == "o"
    assert server["env"]["AUTOSWE_REPO"] == "r"
    assert server["env"]["AUTOSWE_ISSUE_NUMBER"] == "1"
    assert server["env"]["AUTOSWE_TOKEN"] == "ghp_fake"


def test_build_mcp_servers_returns_none_without_comment_id():
    """_build_mcp_servers should return None when no comment_id is set."""
    from autoswe.harness.mcp_config import build_mcp_comment_server as _build_mcp_servers

    task = make_task(comment_id=None)
    # Remove the key entirely to simulate no sticky comment
    del task["_comment_id"]
    repo_cfg = {"provider": "github"}

    result = _build_mcp_servers(task, repo_cfg)
    assert result is None


def test_build_mcp_servers_azure_provider():
    """_build_mcp_servers should pass azure provider correctly."""
    from autoswe.harness.mcp_config import build_mcp_comment_server as _build_mcp_servers

    task = make_task(comment_id=99)
    repo_cfg = {"provider": "azure"}

    result = _build_mcp_servers(task, repo_cfg)
    assert result["autoswe_comment"]["env"]["AUTOSWE_PROVIDER"] == "azure"


# ---------------------------------------------------------------------------
# run_plan passes MCP servers to runner
# ---------------------------------------------------------------------------

# Issue #322 §5.7: the three MCP-advertising backends.  The plan/fix handlers
# attach mcp_servers backend-agnostically (planner.py / coder.py); this axis
# pins the pass-through for every backend that could consume it.  Each profile
# carries a model because the factory fails fast without one for pi/antigravity.
MCP_BACKENDS = [
    ("claude_code", "claude-sonnet-4-5"),
    ("pi", "anthropic/claude-sonnet-4-5"),
    ("antigravity", "gemini-4-neon-high"),
]


@pytest.mark.parametrize("backend,model", MCP_BACKENDS)
def test_run_plan_passes_mcp_servers(tmp_path, mock_gh_post_comment, backend, model):
    """run_plan should pass mcp_servers to runner.run when comment_id is set.

    Parametrised over every MCP-advertising backend (issue §5.7): the handler
    builds the server config backend-agnostically, so each resolved harness —
    including antigravity's eager-name one — must receive it unchanged.
    """
    run_calls = []

    def fake_run(prompt, **kwargs):
        run_calls.append(kwargs)
        return _r("<AUTOSWE_PLAN>\nPlan\n</AUTOSWE_PLAN>")

    task = make_task(comment_id=42)

    with patch("autoswe.harness.planner.create_worktree", return_value=tmp_path):
        with patch("autoswe.harness.planner._find_latest_plan_file", return_value=None):
            with patch(
                "autoswe.harness.planner.resolve_harness",
                return_value={"backend": backend, "model": model},
            ):
                with FETCH_COMMENTS_PATCH:
                    with patch("autoswe.harness.runner.run", side_effect=fake_run):
                        from autoswe.harness.planner import run_plan
                        run_plan(task, {}, {"GITHUB_TOKEN": "tok"})

    assert "mcp_servers" in run_calls[0]
    assert run_calls[0]["mcp_servers"] is not None
    assert "autoswe_comment" in run_calls[0]["mcp_servers"]
    # The parametrised harness actually reached the runner (the axis is real).
    assert run_calls[0]["harness_cfg"]["backend"] == backend


def test_run_plan_no_mcp_servers_without_comment_id(tmp_path, mock_gh_post_comment):
    """run_plan should pass None for mcp_servers when no comment_id."""
    run_calls = []

    def fake_run(prompt, **kwargs):
        run_calls.append(kwargs)
        return _r("<AUTOSWE_PLAN>\nPlan\n</AUTOSWE_PLAN>")

    task = make_task(comment_id=None)
    del task["_comment_id"]

    with patch("autoswe.harness.planner.create_worktree", return_value=tmp_path):
        with patch("autoswe.harness.planner._find_latest_plan_file", return_value=None):
            with FETCH_COMMENTS_PATCH:
                with patch("autoswe.harness.runner.run", side_effect=fake_run):
                    from autoswe.harness.planner import run_plan
                    run_plan(task, {}, {"GITHUB_TOKEN": "tok"})

    assert run_calls[0]["mcp_servers"] is None


# ---------------------------------------------------------------------------
# Coder MCP integration
# ---------------------------------------------------------------------------

def test_coder_build_mcp_servers():
    """coder._build_mcp_servers should return config with comment_id."""
    from autoswe.harness.mcp_config import build_mcp_comment_server as _build_mcp_servers

    task = {
        "owner": "myorg",
        "repo": "myrepo",
        "issue_number": 7,
        "_token": "ghp_secret",
        "_comment_id": 555,
    }
    repo_cfg = {"provider": "github"}

    result = _build_mcp_servers(task, repo_cfg)

    assert result is not None
    server = result["autoswe_comment"]
    assert server["env"]["AUTOSWE_COMMENT_ID"] == "555"
    assert server["env"]["AUTOSWE_OWNER"] == "myorg"
    assert server["env"]["AUTOSWE_ISSUE_NUMBER"] == "7"


def test_coder_build_mcp_servers_none_without_comment_id():
    """coder._build_mcp_servers returns None without comment_id."""
    from autoswe.harness.mcp_config import build_mcp_comment_server as _build_mcp_servers

    task = {"owner": "o", "repo": "r", "issue_number": 1, "_token": "t"}
    result = _build_mcp_servers(task, {})
    assert result is None


@pytest.mark.parametrize("backend,model", MCP_BACKENDS)
def test_run_fix_passes_mcp_servers(tmp_path, backend, model):
    """run_fix should pass mcp_servers to runner when comment_id is set.

    Parametrised over every MCP-advertising backend (issue §5.7) — the fix
    handler attaches the server config the same backend-agnostic way.
    """
    run_calls = []

    def fake_run(prompt, **kwargs):
        run_calls.append(kwargs)
        return _r("Done.", "sess")

    task = make_task(comment_id=77)
    FAKE_COMMIT = {"committed": True, "commit_sha": "abc", "branch": "autoswe/issue-1"}

    with patch("autoswe.harness.coder.create_worktree", return_value=tmp_path):
        with patch(
            "autoswe.harness.coder.resolve_harness",
            return_value={"backend": backend, "model": model},
        ):
            with FETCH_COMMENTS_PATCH:
                with patch("autoswe.harness.runner.run", side_effect=fake_run):
                    with patch("autoswe.harness.coder.commit_and_push", return_value=FAKE_COMMIT):
                        from autoswe.harness.coder import run_fix
                        run_fix(task, cfg={})

    assert run_calls[0]["mcp_servers"] is not None
    assert "autoswe_comment" in run_calls[0]["mcp_servers"]
    # The parametrised harness actually reached the runner (the axis is real).
    assert run_calls[0]["harness_cfg"]["backend"] == backend


# ---------------------------------------------------------------------------
# Deprecated regex fallback warning
# ---------------------------------------------------------------------------

def test_extract_plan_output_logs_deprecation_for_plan_tag(tmp_path, mock_gh_post_comment):
    """Using <AUTOSWE_PLAN> tags should log a deprecation info message."""
    from autoswe.harness.planner import _extract_plan_output

    with patch("autoswe.harness.planner._find_latest_plan_file", return_value=None):
        with patch("autoswe.harness.planner.dbg.info") as mock_info:
            _extract_plan_output("<AUTOSWE_PLAN>\nX\n</AUTOSWE_PLAN>")

    assert mock_info.called
    assert "deprecated" in mock_info.call_args[0][0].lower()
    assert "post_plan" in mock_info.call_args[0][0]


def test_extract_plan_output_logs_deprecation_for_questions_tag(tmp_path, mock_gh_post_comment):
    """Using <AUTOSWE_QUESTIONS> tags should log a deprecation info message."""
    from autoswe.harness.planner import _extract_plan_output

    with patch("autoswe.harness.planner._find_latest_plan_file", return_value=None):
        with patch("autoswe.harness.planner.dbg.info") as mock_info:
            _extract_plan_output("<AUTOSWE_QUESTIONS>\n1. Q?\n</AUTOSWE_QUESTIONS>")

    assert mock_info.called
    assert "deprecated" in mock_info.call_args[0][0].lower()
    assert "post_question" in mock_info.call_args[0][0]


def test_extract_plan_output_no_deprecation_for_plan_file():
    """Plan file path should NOT trigger deprecation warning."""
    from unittest.mock import MagicMock

    from autoswe.harness.planner import _extract_plan_output

    plan_file = MagicMock()
    plan_file.read_text.return_value = "Plan content"

    with patch("autoswe.harness.planner._find_latest_plan_file", return_value=plan_file):
        with patch("autoswe.harness.planner.dbg.warning") as mock_warn:
            _extract_plan_output("some text")

    assert not mock_warn.called


# ---------------------------------------------------------------------------
# Plan detection in fix prompt (MCP + legacy)
# ---------------------------------------------------------------------------

def test_find_plan_in_comments_mcp_format():
    """_find_plan_in_comments should detect MCP-posted plans (## Plan header)."""
    from autoswe.harness.prompts import _find_plan_in_comments

    comments = [
        type("c", (), {"body": "Some other comment"})(),
        type("c", (), {"body": "## Plan\n\nStep 1: Fix A\nStep 2: Fix B\n\n_Reply with `/fix`..._"})(),
    ]

    result = _find_plan_in_comments(comments)
    assert "Step 1: Fix A" in result
    assert "Step 2: Fix B" in result
    # Should strip the "_Reply with" trailing line
    assert "_Reply with" not in result


def test_find_plan_in_comments_legacy_tag_format():
    """_find_plan_in_comments should detect legacy AUTOSWE_PLAN tags."""
    from autoswe.harness.prompts import _find_plan_in_comments

    comments = [
        type("c", (), {"body": "<AUTOSWE_PLAN>\nLegacy plan\n</AUTOSWE_PLAN>"})(),
    ]

    result = _find_plan_in_comments(comments)
    assert "Legacy plan" in result


def test_find_plan_in_comments_none_when_no_plan():
    """_find_plan_in_comments returns empty string when no plan found."""
    from autoswe.harness.prompts import _find_plan_in_comments

    comments = [
        type("c", (), {"body": "Just a regular comment"})(),
    ]
    result = _find_plan_in_comments(comments)
    assert result == ""


def test_find_plan_in_comments_none_on_empty_list():
    """_find_plan_in_comments returns empty string for None/empty input."""
    from autoswe.harness.prompts import _find_plan_in_comments

    assert _find_plan_in_comments(None) == ""
    assert _find_plan_in_comments([]) == ""


# ---------------------------------------------------------------------------
# Resume plan MCP prompt
# ---------------------------------------------------------------------------

def test_resume_plan_prompt_mentions_mcp_tools(tmp_path):
    """resume_plan should pass a prompt mentioning MCP tools."""
    prompts = []

    def fake_run(prompt, **kwargs):
        prompts.append(prompt)
        return _r("<AUTOSWE_PLAN>\nPlan\n</AUTOSWE_PLAN>")

    task = make_task(session_id="sess-1")

    with patch("autoswe.harness.planner.create_worktree", return_value=tmp_path):
        with patch("autoswe.harness.planner._find_latest_plan_file", return_value=None):
            with patch("autoswe.harness.runner.run", side_effect=fake_run):
                from autoswe.harness.planner import resume_plan
                resume_plan(task, "Use approach A.", {}, {})

    assert "mcp__autoswe_comment__post_plan" in prompts[0]
    assert "AskUserQuestion" in prompts[0]


# ---------------------------------------------------------------------------
# Inline comment MCP server config (Feature F)
# ------------------------------------------------------------------


def test_build_inline_comment_server_returns_config():
    """build_mcp_inline_comment_server returns config for GitHub with valid params."""
    from autoswe.harness.mcp_config import build_mcp_inline_comment_server

    task = make_task()
    rc = {"provider": "github"}
    result = build_mcp_inline_comment_server(task, rc, "abc123", 5)

    assert result is not None
    assert "autoswe_inline_comment" in result
    cfg = result["autoswe_inline_comment"]
    assert cfg["env"]["AUTOSWE_PR_NUMBER"] == "5"
    assert cfg["env"]["AUTOSWE_COMMIT_SHA"] == "abc123"
    assert cfg["env"]["AUTOSWE_OWNER"] == "o"


def test_build_inline_comment_server_none_for_azure():
    """Inline comment server is not built for Azure provider."""
    from autoswe.harness.mcp_config import build_mcp_inline_comment_server

    task = make_task()
    rc = {"provider": "azure"}
    result = build_mcp_inline_comment_server(task, rc, "abc123", 5)
    assert result is None


def test_build_inline_comment_server_none_without_sha():
    """Inline comment server requires a commit SHA."""
    from autoswe.harness.mcp_config import build_mcp_inline_comment_server

    task = make_task()
    rc = {"provider": "github"}
    result = build_mcp_inline_comment_server(task, rc, "", 5)
    assert result is None


def test_build_inline_comment_server_none_without_pr():
    """Inline comment server requires a PR number."""
    from autoswe.harness.mcp_config import build_mcp_inline_comment_server

    task = make_task()
    rc = {"provider": "github"}
    result = build_mcp_inline_comment_server(task, rc, "abc123", 0)
    assert result is None


def test_build_inline_comment_server_none_without_pr_none():
    """Inline comment server returns None when pr_number is None."""
    from autoswe.harness.mcp_config import build_mcp_inline_comment_server

    task = make_task()
    rc = {"provider": "github"}
    result = build_mcp_inline_comment_server(task, rc, "abc123", None)
    assert result is None


# ---------------------------------------------------------------------------
# MCP server body validation — post_plan / post_question
# ---------------------------------------------------------------------------

def test_mcp_post_plan_rejects_empty_body():
    """post_plan returns an error when body is empty."""
    import asyncio
    import importlib
    import os
    from unittest.mock import patch

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)
        result = asyncio.run(srv.post_plan(body=""))

    assert any("cannot be empty" in c.text for c in result)


def test_mcp_post_plan_rejects_whitespace_body():
    """post_plan returns an error when body is whitespace-only."""
    import asyncio
    import importlib
    import os
    from unittest.mock import patch

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)
        result = asyncio.run(srv.post_plan(body="   \n  "))

    assert any("cannot be empty" in c.text for c in result)


def test_mcp_post_question_rejects_empty_body():
    """post_question returns an error when body is empty."""
    import asyncio
    import importlib
    import os
    from unittest.mock import patch

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)
        result = asyncio.run(srv.post_question(body=""))

    assert any("cannot be empty" in c.text for c in result)


def test_mcp_post_question_accepts_real_body():
    """post_question passes through with SUPPRESS_POSTING when body is non-empty."""
    import asyncio
    import importlib
    import os
    from unittest.mock import patch

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)
        result = asyncio.run(srv.post_question(body="Is this approach correct?"))

    assert any("suppressed" in c.text for c in result)


# ---------------------------------------------------------------------------
# MCP server post_plan — sticky in-place patch (issue #241)
# ---------------------------------------------------------------------------

@contextmanager
def _load_comment_server(env: dict):
    """Import (reload) the comment server with a controlled env + patched tracker."""
    import importlib
    import os
    from unittest.mock import MagicMock, patch

    tracker = MagicMock()
    tracker.post_comment.return_value = 999
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)
        with patch.object(srv, "get_tracker", return_value=tracker):
            yield srv, tracker


def test_mcp_post_plan_patches_sticky_in_place():
    """post_plan edits the sticky comment in place when AUTOSWE_COMMENT_ID is set.

    No new comment is posted; the body is normalized to start with '## Plan'
    and carries the bot marker.
    """
    import asyncio

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "12345",
        "AUTOSWE_SUPPRESS_POSTING": "0",
    }
    with _load_comment_server(env) as (srv, tracker):
        result = asyncio.run(srv.post_plan(body="Step 1: fix A\nStep 2: test"))

    assert any("Plan posted to planning comment" in c.text for c in result)
    tracker.update_comment.assert_called_once()
    args, _ = tracker.update_comment.call_args
    assert args[0] == 1
    assert args[1] == 12345
    assert args[2].startswith("## Plan\n\n")
    assert "Step 1: fix A" in args[2]
    assert srv.BOT_MARKER in args[2]
    tracker.post_comment.assert_not_called()


def test_mcp_post_plan_normalizes_existing_plan_header_idempotently():
    """A body that already starts with '## Plan' is not double-headed."""
    import asyncio

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "12345",
        "AUTOSWE_SUPPRESS_POSTING": "0",
    }
    with _load_comment_server(env) as (srv, tracker):
        asyncio.run(srv.post_plan(body="## Plan\n\nBody text"))

    args, _ = tracker.update_comment.call_args
    body = args[2]
    assert body.startswith("## Plan\n\nBody text")
    assert body.count("## Plan") == 1


def test_mcp_post_plan_falls_back_to_post_without_comment_id():
    """post_plan posts a new (normalized) comment when no sticky comment exists."""
    import asyncio

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "",
        "AUTOSWE_SUPPRESS_POSTING": "0",
    }
    with _load_comment_server(env) as (srv, tracker):
        result = asyncio.run(srv.post_plan(body="Plan body"))

    assert any("Plan posted (comment_id=999)" in c.text for c in result)
    tracker.post_comment.assert_called_once()
    args, _ = tracker.post_comment.call_args
    assert args[1].startswith("## Plan\n\nPlan body")
    tracker.update_comment.assert_not_called()


def test_mcp_post_plan_falls_back_to_post_when_sticky_edit_fails():
    """When the in-place edit raises, post_plan degrades to a new comment so the
    plan is never lost (mirrors ProgressComment._flush's post-on-edit-failure)."""
    import asyncio

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "12345",
        "AUTOSWE_SUPPRESS_POSTING": "0",
    }
    with _load_comment_server(env) as (srv, tracker):
        tracker.update_comment.side_effect = RuntimeError("edit not supported")
        result = asyncio.run(srv.post_plan(body="Plan body"))

    assert any("Plan posted (comment_id=999)" in c.text for c in result)
    tracker.update_comment.assert_called_once()
    tracker.post_comment.assert_called_once()
    args, _ = tracker.post_comment.call_args
    assert args[1].startswith("## Plan\n\nPlan body")


def test_mcp_post_plan_suppressed_when_minimal_posting():
    """SUPPRESS_POSTING makes post_plan a no-op — no sticky write, no post."""
    import asyncio

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "12345",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with _load_comment_server(env) as (srv, tracker):
        result = asyncio.run(srv.post_plan(body="Plan body"))

    assert any("suppressed" in c.text for c in result)
    tracker.update_comment.assert_not_called()
    tracker.post_comment.assert_not_called()


def test_normalize_plan_comment():
    """normalize_plan_comment guarantees the '## Plan' header, idempotently."""
    from autoswe.tracking.comments import normalize_plan_comment

    assert normalize_plan_comment("Body only").startswith("## Plan\n\nBody only")
    # Existing header is not duplicated
    out = normalize_plan_comment("## Plan\n\nBody")
    assert out == "## Plan\n\nBody"
    # Tolerates leading whitespace and trailing header whitespace
    out = normalize_plan_comment("   ## Plan   \nBody")
    assert out == "## Plan\n\nBody"
    # Header-only body collapses to the bare header, never the empty string
    assert normalize_plan_comment("## Plan") == "## Plan"


# ---------------------------------------------------------------------------
# MCP SDK v1.x / v2.x registration tests (item 1.1)
# ---------------------------------------------------------------------------


@contextmanager
def _reload_with_fake_mcp_v2(module_name: str, env: dict):
    """Reload an MCP server module with a fake mcp.server.MCPServer injected."""
    import importlib
    import os
    import types

    registered: dict[str, object] = {}

    class FakeMCPServer:
        def __init__(self, name: str):
            self.name = name
            self.tools = registered

        def tool(self):
            def decorator(fn):
                self.tools[fn.__name__] = fn
                return fn
            return decorator

    import mcp.server as real_mcp_server

    fake_mcp_server = types.ModuleType("mcp.server")
    fake_mcp_server.__dict__.update(real_mcp_server.__dict__)
    fake_mcp_server.MCPServer = FakeMCPServer

    prev_mcp_server = sys.modules.get("mcp.server")
    prev_mod = sys.modules.pop(module_name, None)
    pkg_name, _, attr_name = module_name.rpartition(".")
    parent_pkg = sys.modules.get(pkg_name) if pkg_name else None
    try:
        sys.modules["mcp.server"] = fake_mcp_server
        with patch.dict(os.environ, env):
            mod = importlib.import_module(module_name)
            yield mod, registered
    finally:
        if prev_mcp_server is not None:
            sys.modules["mcp.server"] = prev_mcp_server
        else:
            sys.modules.pop("mcp.server", None)
        sys.modules.pop(module_name, None)
        if prev_mod is not None:
            sys.modules[module_name] = prev_mod
            if parent_pkg is not None:
                setattr(parent_pkg, attr_name, prev_mod)
        elif parent_pkg is not None and hasattr(parent_pkg, attr_name):
            delattr(parent_pkg, attr_name)


def test_comment_server_v2_registers_distinct_tools():
    """On MCP v2, autoswe_comment_server registers real handlers with (*, body: str)."""
    import asyncio
    import inspect

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "123",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with _reload_with_fake_mcp_v2("mcp_servers.autoswe_comment_server", env) as (srv, registered):
        assert srv._MCP_V2 is True
        assert set(registered.keys()) == {"update_progress", "post_plan", "post_question"}
        assert "_v2_tool" not in registered
        for tool_name, fn in registered.items():
            sig = inspect.signature(fn)
            assert "name" not in sig.parameters, f"{tool_name} should not have a bogus 'name' param"
            assert list(sig.parameters.keys()) == ["body"]
            assert sig.parameters["body"].kind is inspect.Parameter.KEYWORD_ONLY
            result = asyncio.run(fn(body=f"test {tool_name}"))
            assert result and any("suppressed" in c.text for c in result)


def test_comment_server_v1_lists_and_dispatches_tools():
    """On MCP 1.x, autoswe_comment_server registers list_tools and call_tool handlers."""
    import asyncio
    import importlib
    import os

    from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_ISSUE_NUMBER": "1",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMENT_ID": "123",
        "AUTOSWE_SUPPRESS_POSTING": "1",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)

    if srv._MCP_V2:
        pytest.skip("MCP 1.x test requires mcp < 2.0 (installed mcp exposes MCPServer)")
    assert srv._MCP_V2 is False
    assert ListToolsRequest in srv.server.request_handlers
    assert CallToolRequest in srv.server.request_handlers

    list_res = asyncio.run(srv.server.request_handlers[ListToolsRequest](ListToolsRequest()))
    tool_names = [t.name for t in list_res.root.tools]
    assert tool_names == ["update_progress", "post_plan", "post_question"]

    for name in tool_names:
        req = CallToolRequest(params=CallToolRequestParams(name=name, arguments={"body": "hi"}))
        call_res = asyncio.run(srv.server.request_handlers[CallToolRequest](req))
        assert any("suppressed" in c.text for c in call_res.root.content)

    bad_req = CallToolRequest(params=CallToolRequestParams(name="nonexistent", arguments={"body": "hi"}))
    bad_res = asyncio.run(srv.server.request_handlers[CallToolRequest](bad_req))
    assert any("Unknown tool: nonexistent" in c.text for c in bad_res.root.content)


def test_inline_comment_server_v2_registers_tool():
    """On MCP v2, autoswe_inline_comment_server registers post_inline_comment cleanly."""
    import inspect

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_PR_NUMBER": "5",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMIT_SHA": "abc123",
    }
    with _reload_with_fake_mcp_v2("mcp_servers.autoswe_inline_comment_server", env) as (srv, registered):
        assert srv._MCP_V2 is True
        assert list(registered.keys()) == ["post_inline_comment"]
        assert "_v2_tool" not in registered
        sig = inspect.signature(registered["post_inline_comment"])
        assert list(sig.parameters.keys()) == ["file", "line", "body"]
        assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in sig.parameters.values())


# ---------------------------------------------------------------------------
# Safe numeric env var parsing at import time (Section 4.9)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [("", 0), ("  ", 0), ("abc", 0), ("42", 42)])
def test_comment_server_handles_empty_or_invalid_issue_number(raw, expected):
    """autoswe_comment_server imports cleanly for empty/whitespace/non-numeric AUTOSWE_ISSUE_NUMBER."""
    import importlib
    import os

    with patch.dict(os.environ, {"AUTOSWE_ISSUE_NUMBER": raw}):
        import mcp_servers.autoswe_comment_server as srv
        importlib.reload(srv)

    assert expected == srv.ISSUE_NUMBER


@pytest.mark.parametrize("raw,expected", [("", 0), ("  ", 0), ("abc", 0), ("42", 42)])
def test_inline_comment_server_handles_empty_or_invalid_pr_number(raw, expected):
    """autoswe_inline_comment_server imports cleanly for empty/whitespace/non-numeric AUTOSWE_PR_NUMBER."""
    import importlib
    import os

    with patch.dict(os.environ, {"AUTOSWE_PR_NUMBER": raw}):
        import mcp_servers.autoswe_inline_comment_server as srv
        importlib.reload(srv)

    assert expected == srv.PR_NUMBER


def test_inline_comment_server_v1_lists_and_dispatches_tool():
    """On MCP 1.x, autoswe_inline_comment_server registers list_tools and call_tool handlers."""
    import asyncio
    import importlib
    import os

    from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

    env = {
        "AUTOSWE_PROVIDER": "github",
        "AUTOSWE_OWNER": "o",
        "AUTOSWE_REPO": "r",
        "AUTOSWE_PR_NUMBER": "5",
        "AUTOSWE_TOKEN": "tok",
        "AUTOSWE_COMMIT_SHA": "abc123",
    }
    with patch.dict(os.environ, env):
        import mcp_servers.autoswe_inline_comment_server as srv
        importlib.reload(srv)

    if srv._MCP_V2:
        pytest.skip("MCP 1.x test requires mcp < 2.0 (installed mcp exposes MCPServer)")
    assert srv._MCP_V2 is False
    assert ListToolsRequest in srv.server.request_handlers
    assert CallToolRequest in srv.server.request_handlers

    list_res = asyncio.run(srv.server.request_handlers[ListToolsRequest](ListToolsRequest()))
    assert len(list_res.root.tools) == 1
    tool = list_res.root.tools[0]
    assert tool.name == "post_inline_comment"
    assert tool.inputSchema == {
        "type": "object",
        "properties": {
            "file": {"type": "string"},
            "line": {"type": "integer"},
            "body": {"type": "string"},
        },
        "required": ["file", "line", "body"],
    }

    with patch.object(srv, "_post_inline_comment", return_value="https://example.com/c/1") as mock_post:
        ok_req = CallToolRequest(
            params=CallToolRequestParams(
                name="post_inline_comment",
                arguments={"file": "src/foo.py", "line": 42, "body": "nice catch"},
            )
        )
        ok_res = asyncio.run(srv.server.request_handlers[CallToolRequest](ok_req))
        mock_post.assert_called_once_with("src/foo.py", 42, "nice catch")
        assert any("src/foo.py:42" in c.text for c in ok_res.root.content)

    bad_name_req = CallToolRequest(
        params=CallToolRequestParams(name="unknown_tool", arguments={})
    )
    bad_name_res = asyncio.run(srv.server.request_handlers[CallToolRequest](bad_name_req))
    assert any("Unknown tool: unknown_tool" in c.text for c in bad_name_res.root.content)

    for bad_args in ({"file": "a.py", "body": "x"}, {"file": "a.py", "line": "not-an-int", "body": "x"}, {"file": "a.py", "line": True, "body": "x"}):
        bad_line_req = CallToolRequest(
            params=CallToolRequestParams(name="post_inline_comment", arguments=bad_args)
        )
        bad_line_res = asyncio.run(srv.server.request_handlers[CallToolRequest](bad_line_req))
        # MCP 1.x validates against inputSchema before calling our handler.
        assert bad_line_res.root.isError

    # Also verify our handler's defensive guard directly (bypassing schema validation).
    for bad_args in ({"file": "a.py", "body": "x"}, {"file": "a.py", "line": "not-an-int", "body": "x"}, {"file": "a.py", "line": True, "body": "x"}):
        direct_res = asyncio.run(srv._dispatch_call_tool("post_inline_comment", bad_args))
        assert any("line" in c.text.lower() and "integer" in c.text.lower() for c in direct_res)
