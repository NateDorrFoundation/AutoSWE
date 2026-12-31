"""Tests for runner.run() subtype-based retry logic (Part 1 of Codex retry gap fix).

Verifies:
- CodexFake returning subtype="error" then "success" is retried when
  AGENT_RETRY_ON_FAILURE=1.
- No retry fires when max_retries=0 (loop runs once).
- AGENT_RETRY_ON_SUBTYPE override narrows the retryable set (e.g. "error"
  only → "killed" is not retried).
- Claude backend (empty retryable_subtypes) does not retry on subtypes even
  when AGENT_RETRY_ON_FAILURE=1.
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from autoswe.harness.backends.base import RunResult, RunSpec

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cfg(retries: int = 1, subtype_override: str = "") -> dict:
    cfg: dict = {"AGENT_TIMEOUT": 30, "AGENT_RETRY_ON_FAILURE": retries}
    if subtype_override:
        cfg["AGENT_RETRY_ON_SUBTYPE"] = subtype_override
    return cfg


def _make_result(subtype: str) -> RunResult:
    return RunResult(text=f"run-{subtype}", session_id=None, subtype=subtype)


class _SequenceBackend:
    """Backend that returns pre-configured RunResults in sequence."""

    def __init__(self, subtypes: list[str]):
        self._results = [_make_result(s) for s in subtypes]
        self._idx = 0

    @classmethod
    def capabilities(cls) -> set[str]:
        return {"mode", "resume", "progress_stream"}

    @classmethod
    def retryable_subtypes(cls) -> set[str]:
        return {"error", "killed"}

    def run(self, spec: RunSpec):
        async def _go():
            result = self._results[self._idx]
            self._idx = min(self._idx + 1, len(self._results) - 1)
            return result
        return _go()


# ---------------------------------------------------------------------------
# Subtype retry — Codex-style backend
# ---------------------------------------------------------------------------


def test_runner_retries_on_error_subtype():
    """error subtype triggers retry when AGENT_RETRY_ON_FAILURE=1."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["error", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    # Patch get_backend so runner.run() uses our sequence backend
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=1),
        )

    assert result.subtype == "success", f"Expected success after retry, got {result.subtype}"
    assert len(calls) == 2, f"Expected 2 calls (1 retry), got {len(calls)}"


def test_runner_no_retry_when_max_retries_zero():
    """No retry fires when AGENT_RETRY_ON_FAILURE=0 even for error subtype."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["error", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=0),
        )

    assert result.subtype == "error", "Should return first result with no retry"
    assert len(calls) == 1, f"Expected 1 call (no retry), got {len(calls)}"


def test_runner_retries_on_killed_subtype():
    """killed subtype triggers retry when AGENT_RETRY_ON_FAILURE=1."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["killed", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=1),
        )

    assert result.subtype == "success"
    assert len(calls) == 2


def test_runner_subtype_override_narrows_set():
    """AGENT_RETRY_ON_SUBTYPE='error' means 'killed' is NOT retried."""
    from autoswe.harness import runner

    # Backend would retry "killed" by default, but override limits to "error"
    backend = _SequenceBackend(["killed", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=1, subtype_override="error"),
        )

    assert result.subtype == "killed", "killed should not be retried when override='error'"
    assert len(calls) == 1


def test_runner_subtype_override_enables_retry():
    """AGENT_RETRY_ON_SUBTYPE='error' retries error subtype."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["error", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=1, subtype_override="error"),
        )

    assert result.subtype == "success"
    assert len(calls) == 2


def test_runner_no_subtype_retry_for_claude_backend():
    """ClaudeCodeBackend has empty retryable_subtypes — no subtype retry fires."""
    from autoswe.harness import runner
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    # ClaudeCodeBackend.retryable_subtypes() returns set()
    assert ClaudeCodeBackend.retryable_subtypes() == set()

    results = [_make_result("error"), _make_result("success")]
    call_count = [0]

    def fake_asyncio_run(coro):
        coro.close()
        r = results[min(call_count[0], len(results) - 1)]
        call_count[0] += 1
        return r

    with patch.object(asyncio, "run", side_effect=fake_asyncio_run):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=1),
        )

    assert result.subtype == "error", "Claude should not retry on subtype"
    assert call_count[0] == 1


def test_runner_success_subtype_no_retry():
    """success subtype never triggers retry regardless of settings."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["success", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=2),
        )

    assert result.subtype == "success"
    assert len(calls) == 1, "success should not trigger retry"


def test_runner_exhausts_retries_returns_last_result():
    """When all retries fail, the last RunResult is returned (no raise for subtype failures)."""
    from autoswe.harness import runner

    backend = _SequenceBackend(["error", "error", "error"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=2),
        )

    # 3 attempts (initial + 2 retries), final result is returned not raised
    assert result.subtype == "error"
    assert len(calls) == 3


def test_runner_no_retry_on_config_error_subtype():
    """config_error subtype is NEVER retried (Phase 1 agy / codex contract).

    A config-level failure (unknown model, auth) means the profile is wrong;
    burning retries cannot fix it.  It must stay outside every backend's
    retryable_subtypes so the runner returns the FIRST result immediately and
    the FAILED comment carries the CLI's own text (no second run).
    """
    from autoswe.harness import runner

    backend = _SequenceBackend(["config_error", "success"])
    calls: list[str] = []

    original_run = backend.run
    def tracking_run(spec):
        coro = original_run(spec)
        calls.append("call")
        return coro
    backend.run = tracking_run

    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run(
            "test",
            cwd="/tmp",
            cfg=_cfg(retries=2),
        )

    assert result.subtype == "config_error", (
        "config_error must not be retried — the profile is wrong, not the run"
    )
    assert len(calls) == 1, f"Expected 1 call (no retry), got {len(calls)}"


# ---------------------------------------------------------------------------
# Exception-based retry — each backend owns its retryable set (S6 / #169 F-09)
# ---------------------------------------------------------------------------


class _CustomError(Exception):
    """A backend-specific retryable exception not in Claude's SDK set."""


class _RaisingBackend:
    """Backend whose ``run`` raises on the first attempt, then succeeds.

    Its ``retryable_exceptions()`` is a CUSTOM set (``_CustomError``) — proving
    runner.run() retries on the resolved backend's OWN exception tuple, not a
    hard-coded Claude one.
    """

    def __init__(self):
        self.attempts = 0

    @classmethod
    def capabilities(cls) -> set[str]:
        return {"resume", "progress_stream"}

    @classmethod
    def retryable_subtypes(cls) -> set[str]:
        return set()

    @classmethod
    def retryable_exceptions(cls) -> tuple:
        return (_CustomError,)

    def run(self, spec: RunSpec):
        async def _go():
            self.attempts += 1
            if self.attempts == 1:
                raise _CustomError("transient")
            return _make_result("success")
        return _go()


def test_runner_retries_on_backend_own_exception():
    """A member of the backend's retryable_exceptions() tuple is retried."""
    from autoswe.harness import runner

    backend = _RaisingBackend()
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run("test", cwd="/tmp", cfg=_cfg(retries=1))

    assert result.subtype == "success", "backend-specific exception should be retried"
    assert backend.attempts == 2, f"Expected 2 attempts, got {backend.attempts}"


def test_runner_retries_claude_frame_sdk_error_with_fresh_attempt():
    """Claude frame failures use the SDK retry tuple and start a new run."""
    from claude_agent_sdk import ClaudeSDKError

    from autoswe.harness import runner
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    class FrameBackend:
        def __init__(self):
            self.attempts = 0

        @classmethod
        def capabilities(cls):
            return {"resume", "progress_stream"}

        @classmethod
        def retryable_subtypes(cls):
            return set()

        @classmethod
        def retryable_exceptions(cls):
            return ClaudeCodeBackend.retryable_exceptions()

        def run(self, spec):
            async def _go():
                self.attempts += 1
                if self.attempts == 1:
                    raise ClaudeSDKError("bounded frame failure; retry")
                return _make_result("success")

            return _go()

    backend = FrameBackend()
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run("test", cwd=".", cfg=_cfg(retries=1))

    assert result.subtype == "success"
    assert backend.attempts == 2


def test_runner_does_not_retry_on_foreign_exception():
    """An exception NOT in the backend's set is raised, not retried.

    Guard against the F-09 regression: runner must use the resolved
    backend's tuple, so a foreign exception type must not be swallowed.
    """
    from autoswe.harness import runner

    backend = _RaisingBackend()

    def raise_foreign(spec):
        async def _go():
            backend.attempts += 1
            raise OSError("disk fault")
        return _go()

    backend.run = raise_foreign
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        with pytest.raises(OSError):
            runner.run("test", cwd="/tmp", cfg=_cfg(retries=1))

    assert backend.attempts == 1, "foreign exception must not be retried"


class _CliSurfaceBackend:
    """Backend with the antigravity/Codex/pi exception surface.

    ``retryable_exceptions()`` is the CLI-subprocess tuple
    (asyncio.TimeoutError, OSError): the first run raises a spawn-time
    OSError (transient exec failure), the second succeeds.  A RuntimeError
    (the backend's config-death shape from _resolve_agy_executable) is
    raised OUTSIDE the tuple and must propagate untouched.
    """

    def __init__(self, raise_on: type[BaseException], attempts_before_success: int = 1):
        self._raise_on = raise_on
        self._failures_left = attempts_before_success
        self.attempts = 0

    @classmethod
    def capabilities(cls) -> set[str]:
        return {"resume", "progress_stream", "structured_output"}

    @classmethod
    def retryable_subtypes(cls) -> set[str]:
        return {"error", "killed"}

    @classmethod
    def retryable_exceptions(cls) -> tuple:
        import asyncio

        return (asyncio.TimeoutError, OSError)

    def run(self, spec: RunSpec):
        async def _go():
            self.attempts += 1
            if self._failures_left > 0:
                self._failures_left -= 1
                raise self._raise_on("spawn failure")
            return _make_result("success")
        return _go()


def test_runner_retries_spawn_oserror_under_cli_tuple():
    """A spawn-time OSError is retried when the resolved backend declares it.

    This is the agy spawn surface (AntigravityBackend wraps
    create_subprocess_exec's PermissionError/OSError into a retryable
    OSError; _build_argv failures surface elsewhere).  The tuple comes from
    the backend, never from a hard-coded Claude set.
    """
    from autoswe.harness import runner

    backend = _CliSurfaceBackend(OSError)
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run("test", cwd="/tmp", cfg=_cfg(retries=1))

    assert result.subtype == "success", "OSError in the backend tuple must retry"
    assert backend.attempts == 2


def test_runner_does_not_retry_runtimeerror_config_death():
    """RuntimeError (agy's config-error conversion) is outside the CLI tuple.

    _resolve_agy_executable and the spawn-time FileNotFoundError catch both
    raise RuntimeError precisely so the runner does NOT burn every attempt
    on a broken profile — it must surface after ONE attempt.
    """
    from autoswe.harness import runner

    backend = _CliSurfaceBackend(RuntimeError)
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        with pytest.raises(RuntimeError):
            runner.run("test", cwd="/tmp", cfg=_cfg(retries=2))

    assert backend.attempts == 1, "RuntimeError config death must not be retried"


def test_runner_retryable_exceptions_fallback_when_missing():
    """A backend lacking retryable_exceptions() gets an empty retry set.

    runner._retryable_exceptions() falls back to () — no exception is treated
    as retryable, so the very first exception propagates.
    """
    from autoswe.harness import runner

    class _NoRetryBackend(_SequenceBackend):
        @classmethod
        def retryable_exceptions(cls) -> tuple:
            return ()

        def run(self, spec: RunSpec):
            async def _go():
                raise ValueError("boom")
            return _go()

    backend = _NoRetryBackend(["success"])
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        with pytest.raises(ValueError):
            runner.run("test", cwd="/tmp", cfg=_cfg(retries=1))


# ---------------------------------------------------------------------------
# State isolation across retries (Section 4.5 / issue #184 identity invariant)
# ---------------------------------------------------------------------------


def test_runner_resets_state_on_exception_retry():
    """Mutations to spec.state in attempt 1 do not leak into attempt 2 on exception retry."""
    from autoswe.harness import runner

    seen_states: list[dict] = []
    seen_ids: list[int] = []

    class _MutatingRaisingBackend:
        def __init__(self):
            self.attempts = 0

        @classmethod
        def capabilities(cls) -> set[str]:
            return {"resume", "progress_stream"}

        @classmethod
        def retryable_subtypes(cls) -> set[str]:
            return set()

        @classmethod
        def retryable_exceptions(cls) -> tuple:
            return (_CustomError,)

        def run(self, spec: RunSpec):
            async def _go():
                self.attempts += 1
                seen_ids.append(id(spec.state))
                seen_states.append(dict(spec.state))
                assert spec.state["nested"] == ["initial"]
                if self.attempts == 1:
                    spec.state["asked_question_md"] = "stale question"
                    spec.state["nested"].append("from-attempt-1")
                    raise _CustomError("transient")
                spec.state["asked_question_md"] = "winning question"
                spec.state["nested"].append("from-attempt-2")
                return _make_result("success")
            return _go()

    state = {"nested": ["initial"]}
    backend = _MutatingRaisingBackend()
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run("test", cwd="/tmp", cfg=_cfg(retries=1), state=state)

    assert result.subtype == "success"
    assert backend.attempts == 2
    # Issue #184 invariant: same dict object on every attempt.
    assert seen_ids == [id(state), id(state)]
    # Attempt 2 did not see attempt 1's mutations.
    assert "asked_question_md" not in seen_states[1]
    # Winning attempt's mutations remain in caller's state dict.
    assert state["asked_question_md"] == "winning question"
    assert state["nested"] == ["initial", "from-attempt-2"]


def test_runner_resets_state_on_subtype_retry():
    """Mutations to spec.state in attempt 1 do not leak into attempt 2 on subtype retry."""
    from autoswe.harness import runner

    seen_states: list[dict] = []
    seen_ids: list[int] = []

    class _MutatingSubtypeBackend:
        def __init__(self):
            self.attempts = 0

        @classmethod
        def capabilities(cls) -> set[str]:
            return {"mode", "resume", "progress_stream"}

        @classmethod
        def retryable_subtypes(cls) -> set[str]:
            return {"error"}

        def run(self, spec: RunSpec):
            async def _go():
                self.attempts += 1
                seen_ids.append(id(spec.state))
                seen_states.append(dict(spec.state))
                if self.attempts == 1:
                    spec.state["asked_question_md"] = "stale question"
                    spec.state["plan_posted"] = True
                    return _make_result("error")
                spec.state["question_posted"] = True
                return _make_result("success")
            return _go()

    state: dict = {"initial": 1}
    backend = _MutatingSubtypeBackend()
    with patch("autoswe.harness.runner.ClaudeCodeBackend", return_value=backend):
        result = runner.run("test", cwd="/tmp", cfg=_cfg(retries=1), state=state)

    assert result.subtype == "success"
    assert backend.attempts == 2
    assert seen_ids == [id(state), id(state)]
    assert "asked_question_md" not in seen_states[1]
    assert "plan_posted" not in seen_states[1]
    assert state == {"initial": 1, "question_posted": True}
