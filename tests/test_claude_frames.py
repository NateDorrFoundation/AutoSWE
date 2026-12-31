"""Regression tests for raw Claude Task/TaskOutput frame bounding."""
from __future__ import annotations

import asyncio
import copy
import json
from unittest.mock import patch

import pytest

from autoswe.harness.backends.claude_frames import (
    FRAME_LIMIT_BYTES,
    TASK_FIELD_LIMIT_BYTES,
    TASK_OUTPUT_DUPLICATE_MARKER,
    TASK_OUTPUT_TRUNCATION_MARKER,
    FrameSanitizationError,
    _SanitizingReceiveStream,
    _SanitizingTransport,
    bound_task_output_value,
    sanitize_ndjson_frame,
)


class _FakeReceiveStream:
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


async def _collect(stream):
    return [chunk async for chunk in stream]


def test_duplicate_raw_frame_over_two_mib_is_bounded_before_guard():
    payload = "x" * (2 * 1024 * 1024)
    frame = {
        "type": "user",
        "tool_use_result": {
            "task": {"output": payload, "result": payload},
            "retrieval_status": "success",
        },
    }
    original = copy.deepcopy(frame)
    line = json.dumps(frame)

    sanitized = sanitize_ndjson_frame(line)
    bounded = json.loads(sanitized)["tool_use_result"]["task"]

    assert frame == original
    assert len(bounded["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded["output"].endswith(TASK_OUTPUT_TRUNCATION_MARKER)
    assert bounded["result"] == TASK_OUTPUT_DUPLICATE_MARKER
    assert len(sanitized.encode("utf-8")) <= FRAME_LIMIT_BYTES
    assert payload not in sanitized


def test_utf8_byte_limit_and_different_values_are_independent():
    output = "é" * TASK_FIELD_LIMIT_BYTES
    result = "y" * (TASK_FIELD_LIMIT_BYTES + 100)
    value = {"task": {"output": output, "result": result}}

    bounded, changed = bound_task_output_value(value)

    assert changed
    assert value["task"]["output"] == output
    assert len(bounded["task"]["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert len(bounded["task"]["result"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded["task"]["output"].endswith(TASK_OUTPUT_TRUNCATION_MARKER)
    assert bounded["task"]["result"].endswith(TASK_OUTPUT_TRUNCATION_MARKER)


def test_identical_large_copies_are_deduplicated():
    payload = "same" * (TASK_FIELD_LIMIT_BYTES // 4 + 1)
    bounded, changed = bound_task_output_value(
        {"task": {"output": payload, "result": payload}}
    )

    assert changed
    assert len(bounded["task"]["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded["task"]["result"] == TASK_OUTPUT_DUPLICATE_MARKER


def test_single_output_shape_is_bounded_without_tool_id():
    line = json.dumps({"tool_use_result": {"output": "x" * 40000}})

    bounded = json.loads(sanitize_ndjson_frame(line))["tool_use_result"]

    assert len(bounded["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded["output"].endswith(TASK_OUTPUT_TRUNCATION_MARKER)


def test_direct_raw_string_uses_field_limit_without_tool_id():
    line = json.dumps({"toolUseResult": "x" * (TASK_FIELD_LIMIT_BYTES + 100)})

    bounded = json.loads(sanitize_ndjson_frame(line))["toolUseResult"]

    assert len(bounded.encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded.endswith(TASK_OUTPUT_TRUNCATION_MARKER)


def test_serialized_task_string_is_bounded():
    task = json.dumps({"output": "x" * 40000, "result": "y" * 40000})
    line = json.dumps({"tool_use_result": {"task": task}})

    bounded = json.loads(sanitize_ndjson_frame(line))["tool_use_result"]["task"]

    assert isinstance(bounded, str)
    assert len(bounded.encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert bounded.endswith(TASK_OUTPUT_TRUNCATION_MARKER)


def test_unrepairable_frame_uses_controlled_error_without_payload():
    line = json.dumps(
        {
            "tool_use_result": {
                "task": {"output": "x" * 40000, "result": "y" * 40000}
            },
            "metadata": "z" * FRAME_LIMIT_BYTES,
        }
    )

    with pytest.raises(FrameSanitizationError) as exc_info:
        sanitize_ndjson_frame(line)

    assert "zzzz" not in str(exc_info.value)
    assert "40000" not in str(exc_info.value)


def test_split_stream_sanitizes_and_preserves_control_frames():
    assistant = {
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": "task-1", "name": "TaskOutput"}]
        },
    }
    result = {
        "type": "user",
        "parent_tool_use_id": "task-1",
        "tool_use_result": {"output": "q" * (2 * 1024 * 1024)},
    }
    small = json.dumps({"type": "control", "value": "ok"})
    raw = "\n".join((json.dumps(assistant), json.dumps(result), small, "status"))
    source = _FakeReceiveStream([raw[:17], raw[17:100000], raw[100000:]])
    stream = _SanitizingReceiveStream(source)

    async def exercise():
        lines = await _collect(stream)
        await stream.aclose()
        return lines

    lines = asyncio.run(exercise())
    output = "".join(lines)
    assert json.dumps(assistant) in output
    assert small in output
    assert "status" in output
    sanitized_result = next(
        json.loads(line)
        for line in lines
        if line.startswith("{") and '"tool_use_result"' in line
    )
    bounded = sanitized_result["tool_use_result"]
    assert len(bounded["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert source.closed


def test_small_control_and_non_json_frames_pass_through():
    for line in ('{"type":"control"}', "status", "[SandboxDebug] debug", ""):
        assert sanitize_ndjson_frame(line) == line


def test_non_string_tool_name_is_ignored_safely():
    line = json.dumps(
        {"message": {"content": [{"type": "tool_use", "name": ["Task"]}]}}
    )

    assert sanitize_ndjson_frame(line) == line


def test_oversized_unterminated_stream_chunk_is_controlled_error(monkeypatch):
    import autoswe.harness.backends.claude_frames as frames

    monkeypatch.setattr(frames, "MAX_RAW_FRAME_BYTES", 32)
    source = _FakeReceiveStream(["x" * 33])
    stream = _SanitizingReceiveStream(source)

    with pytest.raises(FrameSanitizationError):
        asyncio.run(_collect(stream))
    assert isinstance(stream.frame_error, FrameSanitizationError)


def test_malformed_json_frame_is_controlled_error():
    for line in ('{"tool_use_result":', '{"metadata":'):
        with pytest.raises(FrameSanitizationError) as exc_info:
            sanitize_ndjson_frame(line)

        assert line not in str(exc_info.value)


def test_unterminated_malformed_json_tail_is_controlled_error():
    raw_line = '{"metadata":"raw-secret-payload"'
    stream = _SanitizingReceiveStream(_FakeReceiveStream([raw_line]))

    with pytest.raises(FrameSanitizationError) as exc_info:
        asyncio.run(_collect(stream))

    assert raw_line not in str(exc_info.value)
    assert "raw-secret-payload" not in str(exc_info.value)


def test_transport_normalizes_sdk_json_error_before_query_reader():
    from claude_agent_sdk._errors import CLIJSONDecodeError

    raw_line = '{"tool_use_result":"raw-secret-payload"}'

    class FakeInner:
        def __init__(self):
            self._stdout_stream = _FakeReceiveStream([])

        def read_messages(self):
            async def messages():
                if False:  # pragma: no cover - make this an async generator
                    yield
                raise CLIJSONDecodeError(raw_line, ValueError("invalid JSON"))

            return messages()

    transport = _SanitizingTransport(FakeInner())

    async def exercise():
        try:
            async for _ in transport.read_messages():
                pass
        except Exception as error:
            # Query's task reader logs/converts ordinary exceptions.  The
            # outer transport adapter must have replaced the raw SDK error.
            assert raw_line not in str(error)
            assert "raw-secret-payload" not in str(error)
            raise

    with pytest.raises(FrameSanitizationError) as exc_info:
        asyncio.run(exercise())

    assert raw_line not in str(exc_info.value)
    assert "raw-secret-payload" not in str(exc_info.value)
    assert isinstance(transport.frame_error, FrameSanitizationError)


def test_transport_delegates_lifecycle_and_closes_wrapped_stream():
    class FakeInner:
        def __init__(self):
            self._stdout_stream = _FakeReceiveStream(["status\n"])
            self.closed = False
            self.connected = False
            self.ended = False
            self.written = None

        async def connect(self):
            self.connected = True

        def read_messages(self):
            return "messages"

        async def write(self, data):
            self.written = data

        async def close(self):
            # Match SDK subprocess cleanup, which clears the stream reference.
            self.closed = True

        def is_ready(self):
            return True

        async def end_input(self):
            self.ended = True

    async def exercise():
        inner = FakeInner()
        transport = _SanitizingTransport(inner)
        await transport.connect()
        assert isinstance(inner._stdout_stream, _SanitizingReceiveStream)
        assert transport.read_messages() == "messages"
        await transport.write("input")
        assert transport.is_ready()
        await transport.end_input()
        await transport.close()
        assert inner.connected and inner.closed and inner.ended
        assert inner.written == "input"
        assert inner._stdout_stream._stream.closed

    asyncio.run(exercise())


def test_backend_normalizes_frame_errors_without_raw_payload():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    raw_payload = "raw-secret-payload"

    async def fake_query(prompt, options, transport=None):
        if False:  # pragma: no cover - make this an async generator
            yield
        raise FrameSanitizationError(raw_payload)

    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError) as exc_info:
            asyncio.run(ClaudeCodeBackend()._run_async(spec))

    assert raw_payload not in str(exc_info.value)
    assert "retry" in str(exc_info.value)


def test_backend_normalizes_sdk_json_decode_error_without_raw_line():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError
    from claude_agent_sdk._errors import CLIJSONDecodeError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    raw_line = '{"tool_use_result":"raw-secret-payload"}'

    async def fake_query(prompt, options, transport=None):
        if False:  # pragma: no cover - make this an async generator
            yield
        raise CLIJSONDecodeError(raw_line, ValueError("invalid JSON"))

    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError) as exc_info:
            asyncio.run(ClaudeCodeBackend()._run_async(spec))

    assert raw_line not in str(exc_info.value)
    assert "raw-secret-payload" not in str(exc_info.value)
    assert "retry" in str(exc_info.value)


def test_backend_normalizes_wrapped_sdk_json_error():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError
    from claude_agent_sdk._errors import CLIJSONDecodeError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    raw_line = '{"tool_use_result":"raw-secret-payload"}'

    class WrappedError(Exception):
        def __init__(self, error):
            super().__init__("wrapped SDK failure")
            self.exceptions = [error]

    async def fake_query(prompt, options, transport=None):
        if False:  # pragma: no cover - make this an async generator
            yield
        raise WrappedError(CLIJSONDecodeError(raw_line, ValueError("invalid JSON")))

    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError) as exc_info:
            asyncio.run(ClaudeCodeBackend()._run_async(spec))

    assert raw_line not in str(exc_info.value)
    assert "raw-secret-payload" not in str(exc_info.value)
    assert "retry" in str(exc_info.value)


def test_backend_rechecks_recorded_frame_error_before_returning_result():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    raw_payload = "raw-secret-payload"

    async def fake_query(prompt, options, transport=None):
        transport._frame_error = FrameSanitizationError(raw_payload)
        yield object()  # An SDK suppression must not turn this into success.

    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError) as exc_info:
            asyncio.run(ClaudeCodeBackend()._run_async(spec))

    assert raw_payload not in str(exc_info.value)


def test_backend_normalizes_sdk_buffer_error_without_partial_success():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    async def fake_query(prompt, options, transport=None):
        if False:  # pragma: no cover - make this an async generator
            yield
        raise ValueError("JSON message exceeded maximum buffer size of 2097152 bytes")

    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError) as exc_info:
            asyncio.run(ClaudeCodeBackend()._run_async(spec))

    assert "2097152" not in str(exc_info.value)
    assert "retry" in str(exc_info.value)


def test_sdk_without_transport_seam_fails_closed():
    import claude_agent_sdk as sdk
    from claude_agent_sdk import ClaudeSDKError

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend

    async def fake_query(prompt, options):
        if False:  # pragma: no cover - make this an async generator
            yield

    fake_query.__module__ = "claude_agent_sdk.query"
    spec = RunSpec(prompt="p", cwd=".", mode="plan")
    with patch.object(sdk, "query", fake_query):
        with pytest.raises(ClaudeSDKError, match="does not support bounded"):
            asyncio.run(ClaudeCodeBackend()._run_async(spec))


def test_transport_forwards_resume_fork_env_and_stdio_options():
    from dataclasses import replace

    import claude_agent_sdk as sdk

    from autoswe.harness.backends.base import RunSpec
    from autoswe.harness.backends.claude_code import ClaudeCodeBackend
    from autoswe.harness.backends.claude_frames import make_sanitizing_transport

    captured = {}

    async def fake_query(prompt, options, transport=None):
        captured["options"] = options
        captured["transport"] = transport
        if False:  # pragma: no cover - make this an async generator
            yield

    async def can_use_tool(_name, _input, _ctx):
        return {"behavior": "allow"}

    spec = RunSpec(
        prompt="p",
        cwd=".",
        mode="read_write",
        resume="session-123",
        fork_session=True,
        can_use_tool=can_use_tool,
        cli_path="claude-test",
        env_overrides={"AUTOSWE_FRAME_TEST": "yes"},
    )
    with patch.object(sdk, "query", fake_query):
        asyncio.run(ClaudeCodeBackend()._run_async(spec))

    inner_options = captured["transport"]._inner._options
    assert inner_options.resume == "session-123"
    assert inner_options.fork_session is True
    assert inner_options.permission_prompt_tool_name == "stdio"
    assert inner_options.cli_path == "claude-test"
    assert inner_options.env["AUTOSWE_FRAME_TEST"] == "yes"
    assert captured["options"].can_use_tool is can_use_tool

    positioned = replace(captured["options"], resume_session_at="message-123")
    positioned_transport = make_sanitizing_transport("p", positioned)
    assert positioned_transport._inner._options.resume_session_at == "message-123"


def test_non_task_tool_use_result_is_bounded_at_64kib():
    """Oversized Read/Grep/Bash tool_use_result fields are bounded to 64 KiB."""
    from autoswe.harness.backends.claude_frames import (
        TASK_OUTPUT_TRUNCATION_MARKER,
        TOOL_RESULT_FIELD_LIMIT_BYTES,
        sanitize_ndjson_frame,
    )

    big_stdout = "g" * (200 * 1024)
    frame = {
        "type": "user",
        "tool_use_result": {
            "stdout": big_stdout,
            "stderr": "",
            "interrupted": False,
        },
    }
    raw = json.dumps(frame)
    sanitized = sanitize_ndjson_frame(raw)
    parsed = json.loads(sanitized)
    stdout = parsed["tool_use_result"]["stdout"]
    assert len(stdout.encode("utf-8")) <= TOOL_RESULT_FIELD_LIMIT_BYTES
    assert stdout.endswith(TASK_OUTPUT_TRUNCATION_MARKER)
    assert parsed["tool_use_result"]["interrupted"] is False


def test_non_task_tool_result_content_block_is_bounded_at_64kib():
    """Oversized tool_result content blocks (Read/Grep/Bash) are bounded to 64 KiB."""
    from autoswe.harness.backends.claude_frames import (
        TASK_OUTPUT_TRUNCATION_MARKER,
        TOOL_RESULT_FIELD_LIMIT_BYTES,
        sanitize_ndjson_frame,
    )

    big_file = "é" * (50 * 1024)  # 100 KiB UTF-8
    frame = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "toolu_read_1",
                    "content": big_file,
                }
            ],
        },
    }
    raw = json.dumps(frame, ensure_ascii=False)
    sanitized = sanitize_ndjson_frame(raw)
    parsed = json.loads(sanitized)
    content = parsed["message"]["content"][0]["content"]
    assert len(content.encode("utf-8")) <= TOOL_RESULT_FIELD_LIMIT_BYTES
    assert content.endswith(TASK_OUTPUT_TRUNCATION_MARKER)


def test_small_non_task_tool_result_passes_through_unchanged():
    """Small tool_result frames are returned byte-for-byte without rewrite."""
    from autoswe.harness.backends.claude_frames import sanitize_ndjson_frame

    frame = {
        "type": "user",
        "tool_use_result": {"stdout": "ok\n", "stderr": ""},
    }
    raw = json.dumps(frame)
    assert sanitize_ndjson_frame(raw) == raw


def test_post_tool_use_bound_tool_output_second_pass_within_limit():
    """When 64 KiB per-string truncation still exceeds FRAME_LIMIT_BYTES, bound further."""
    from autoswe.harness.backends.claude_code import _post_tool_use_bound_tool_output
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    # 40 strings * 70 KiB each: after 64 KiB pass -> 2.5 MiB (> 1 MiB limit);
    # after 32 KiB pass -> 1.25 MiB (> 1 MiB limit); after limit=0 -> empty strings.
    response = {f"k{i}": "x" * (70 * 1024) for i in range(40)}
    result = asyncio.run(
        _post_tool_use_bound_tool_output({"tool_response": response}, "tu_1", None)
    )
    updated = result["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(updated, dict)
    assert set(updated.keys()) == set(response.keys())
    serialized = json.dumps(updated, ensure_ascii=False, separators=(",", ":"))
    assert len(serialized.encode("utf-8", errors="surrogatepass")) <= FRAME_LIMIT_BYTES


def test_post_tool_use_bound_tool_output_many_short_strings_exceeding_frame_limit():
    """Even when no single string exceeds 64 KiB, oversized aggregate output is bounded."""
    from autoswe.harness.backends.claude_code import _post_tool_use_bound_tool_output
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    # 40 strings * 30 KiB each (~1.2 MiB total), none exceeding 64 KiB.
    response = {"items": ["y" * (30 * 1024) for _ in range(40)]}
    result = asyncio.run(
        _post_tool_use_bound_tool_output({"tool_response": response}, "tu_2", None)
    )
    updated = result["hookSpecificOutput"]["updatedToolOutput"]
    assert isinstance(updated, dict)
    assert len(updated["items"]) == 40
    serialized = json.dumps(updated, ensure_ascii=False, separators=(",", ":"))
    assert len(serialized.encode("utf-8", errors="surrogatepass")) <= FRAME_LIMIT_BYTES


def test_post_tool_use_bound_tool_output_container_overhead_uses_placeholder():
    """When container/key overhead cannot fit even with limit=0, return truncation marker."""
    from autoswe.harness.backends.claude_code import (
        _TASK_OUTPUT_TRUNCATION_MARKER,
        _post_tool_use_bound_tool_output,
    )
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    # Key names alone exceed FRAME_LIMIT_BYTES (1 MiB) even with empty values.
    response = {f"key_{i:06d}_padding": "" for i in range(60_000)}
    result = asyncio.run(
        _post_tool_use_bound_tool_output({"tool_response": response}, "tu_3", None)
    )
    updated = result["hookSpecificOutput"]["updatedToolOutput"]
    assert updated == _TASK_OUTPUT_TRUNCATION_MARKER
    assert len(updated.encode("utf-8")) <= FRAME_LIMIT_BYTES


def test_post_tool_use_bound_tool_output_small_and_non_serializable_noop():
    """Small unchanged and non-serializable tool responses still return {}."""
    from autoswe.harness.backends.claude_code import _post_tool_use_bound_tool_output

    assert (
        asyncio.run(
            _post_tool_use_bound_tool_output(
                {"tool_response": {"stdout": "ok"}}, "tu_4", None
            )
        )
        == {}
    )
    assert (
        asyncio.run(
            _post_tool_use_bound_tool_output(
                {"tool_response": {"bad": object()}}, "tu_5", None
            )
        )
        == {}
    )


def test_post_tool_use_control_request_prebounded_preserves_hook_update():
    """PostToolUse control_request frames >2 MiB sanitize and still emit updatedToolOutput."""
    from autoswe.harness.backends.claude_code import (
        _post_tool_use_bound_task_output,
        _post_tool_use_bound_tool_output,
    )
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    big = "x" * (1_200_000)
    task_frame = {
        "type": "control_request",
        "request_id": "req-task",
        "request": {
            "subtype": "hook_callback",
            "callback_id": "hook_0",
            "tool_use_id": "tu_task",
            "input": {
                "hook_event_name": "PostToolUse",
                "tool_name": "TaskOutput",
                "tool_response": {"task_id": "t1", "output": big, "result": big},
            },
        },
    }
    raw_task = json.dumps(task_frame)
    assert len(raw_task.encode("utf-8")) > 2 * 1024 * 1024
    sanitized_task = sanitize_ndjson_frame(raw_task)
    assert len(sanitized_task.encode("utf-8")) <= FRAME_LIMIT_BYTES
    parsed_task = json.loads(sanitized_task)
    hook_input_task = parsed_task["request"]["input"]
    assert hook_input_task.get("_autoswe_prebounded") is True
    hook_res_task = asyncio.run(
        _post_tool_use_bound_task_output(hook_input_task, "tu_task", None)
    )
    assert hook_res_task["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "updatedToolOutput" in hook_res_task["hookSpecificOutput"]

    read_frame = {
        "type": "control_request",
        "request_id": "req-read",
        "request": {
            "subtype": "hook_callback",
            "callback_id": "hook_1",
            "tool_use_id": "tu_read",
            "input": {
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_response": {"content": "r" * (1_500_000)},
            },
        },
    }
    raw_read = json.dumps(read_frame)
    sanitized_read = sanitize_ndjson_frame(raw_read)
    assert len(sanitized_read.encode("utf-8")) <= FRAME_LIMIT_BYTES
    parsed_read = json.loads(sanitized_read)
    hook_input_read = parsed_read["request"]["input"]
    assert hook_input_read.get("_autoswe_prebounded") is True
    hook_res_read = asyncio.run(
        _post_tool_use_bound_tool_output(hook_input_read, "tu_read", None)
    )
    assert hook_res_read["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "updatedToolOutput" in hook_res_read["hookSpecificOutput"]


def test_agent_tool_use_result_content_and_prompt_sanitized():
    """Agent tool_use_result with oversized content[] and prompt sanitizes under limit."""
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    task_ids: set[str] = set()
    use_frame = json.dumps({
        "type": "assistant",
        "message": {
            "content": [{"type": "tool_use", "id": "tu_agent", "name": "Agent", "input": {}}]
        },
    })
    assert sanitize_ndjson_frame(use_frame, task_tool_ids=task_ids) == use_frame
    assert "tu_agent" in task_ids

    res_frame = json.dumps({
        "type": "user",
        "message": {
            "content": [{"type": "tool_result", "tool_use_id": "tu_agent", "content": "ok"}]
        },
        "tool_use_result": {
            "prompt": "p" * 200_000,
            "content": [{"type": "text", "text": "a" * 1_500_000}],
        },
    })
    sanitized = sanitize_ndjson_frame(res_frame, task_tool_ids=task_ids)
    assert len(sanitized.encode("utf-8")) <= FRAME_LIMIT_BYTES
    parsed = json.loads(sanitized)
    assert len(parsed["tool_use_result"]["prompt"].encode("utf-8")) <= 32 * 1024
    assert len(parsed["tool_use_result"]["content"][0]["text"].encode("utf-8")) <= 32 * 1024


def test_task_shaped_oversized_metadata_fallback():
    """Task-shaped tool_use_result with small output + huge metadata fits under limit."""
    from autoswe.harness.backends.claude_frames import FRAME_LIMIT_BYTES

    frame = json.dumps({
        "type": "user",
        "tool_use_result": {
            "task_id": "t-meta",
            "output": "small",
            "result": "small",
            "metadata": {"blob": "m" * 1_200_000},
        },
    })
    sanitized = sanitize_ndjson_frame(frame)
    assert len(sanitized.encode("utf-8")) <= FRAME_LIMIT_BYTES
    parsed = json.loads(sanitized)
    assert parsed["tool_use_result"]["output"] == "small"
    assert len(parsed["tool_use_result"]["metadata"]["blob"].encode("utf-8")) <= 32 * 1024


def test_sanitizing_transport_wraps_real_subprocess_cli_reader_over_2mib():
    """Real SubprocessCLITransport._read_messages_impl() reads >2 MiB frames via _SanitizingTransport."""
    sdk_cli = pytest.importorskip("claude_agent_sdk._internal.transport.subprocess_cli")
    sdk_types = pytest.importorskip("claude_agent_sdk.types")

    SubprocessCLITransport = sdk_cli.SubprocessCLITransport
    ClaudeAgentOptions = sdk_types.ClaudeAgentOptions

    big = "x" * (1_200_000)
    raw_line = (
        json.dumps(
            {
                "type": "user",
                "tool_use_result": {
                    "task_id": "t-real",
                    "output": big,
                    "result": big,
                },
            }
        )
        + "\n"
    )
    assert len(raw_line.encode("utf-8")) > 2 * 1024 * 1024

    class _DummyProcess:
        async def wait(self):
            return 0

    inner = SubprocessCLITransport(prompt="hi", options=ClaudeAgentOptions())
    inner._process = _DummyProcess()
    inner._max_buffer_size = FRAME_LIMIT_BYTES
    # Split across chunks to exercise _LineFramer + _SanitizingReceiveStream together.
    mid = len(raw_line) // 2
    inner._stdout_stream = _FakeReceiveStream([raw_line[:mid], raw_line[mid:]])
    inner._ready = True

    transport = _SanitizingTransport(inner)

    async def _run():
        return [msg async for msg in transport.read_messages()]

    messages = asyncio.run(_run())
    assert len(messages) == 1
    tur = messages[0]["tool_use_result"]
    assert len(tur["output"].encode("utf-8")) <= TASK_FIELD_LIMIT_BYTES
    assert tur["result"] == TASK_OUTPUT_DUPLICATE_MARKER

