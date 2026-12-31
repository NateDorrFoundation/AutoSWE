"""Bound Claude Task/TaskOutput payloads before the SDK frames stdout.

The PostToolUse hook in :mod:`claude_code` bounds the visible tool result, but
the CLI also puts a raw ``tool_use_result`` copy on stdout.  This module is the
raw-frame boundary: it sanitizes complete NDJSON lines before the SDK's line
framer applies its buffer guard.

No SDK modules are imported at module import time.  In particular, importing
this module must remain safe when another coding backend is in use.
"""
from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import replace
from typing import Any

# The field limit includes the truncation marker.  It is deliberately a byte
# limit: a transcript can contain multi-byte UTF-8 characters.
TASK_FIELD_LIMIT_BYTES = 32 * 1024
TOOL_RESULT_FIELD_LIMIT_BYTES = 64 * 1024
TASK_OUTPUT_TRUNCATION_MARKER = "\n... [truncated]"
TASK_OUTPUT_DUPLICATE_MARKER = "\n... [duplicate of output omitted]"
TASK_OUTPUT_PAYLOAD_KEYS = frozenset({"output", "result"})

# A normal sanitized Task frame is far below this ceiling.  The ceiling is a
# safety net for unrelated metadata or a malformed payload that cannot be
# repaired safely; exceeding it is a controlled AutoSWE error, not a raw log.
FRAME_LIMIT_BYTES = 1024 * 1024
# Raw input needs some headroom for the duplicated copies that are about to be
# removed.  Buffering is still bounded, and pathological frames fail closed.
MAX_RAW_FRAME_BYTES = 16 * 1024 * 1024

_TASK_TOOL_NAMES = frozenset({"Task", "TaskOutput", "Agent"})
_MISSING = object()


class FrameSanitizationError(Exception):
    """A controlled, raw-data-free Claude response-frame failure."""

    def __init__(self, message: str = "Claude response frame could not be safely bounded"):
        super().__init__(message)


def _utf8_size(value: str) -> int:
    """Return UTF-8 size, tolerating lone surrogates in decoded JSON strings."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        return len(value.encode("utf-8", errors="surrogatepass"))


def truncate_utf8(
    value: str,
    limit: int = TASK_FIELD_LIMIT_BYTES,
    marker: str = TASK_OUTPUT_TRUNCATION_MARKER,
) -> str:
    """Truncate *value* to a UTF-8 byte limit, including *marker*.

    The input is never mutated.  Decoding with ``ignore`` removes only the
    incomplete trailing code point when a multi-byte character crosses the
    boundary; valid input strings cannot contain invalid UTF-8 otherwise.
    """
    if limit <= 0:
        return ""
    encoded = value.encode("utf-8", errors="surrogatepass")
    if len(encoded) <= limit:
        return value
    marker_bytes = marker.encode("utf-8", errors="surrogatepass")
    if len(marker_bytes) >= limit:
        return marker_bytes[:limit].decode("utf-8", errors="ignore")
    prefix = encoded[: limit - len(marker_bytes)]
    return prefix.decode("utf-8", errors="ignore") + marker


def _serialized_value_size(value: Any) -> int:
    if isinstance(value, str):
        return _utf8_size(value)
    try:
        serialized = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return len(serialized.encode("utf-8", errors="surrogatepass"))
    except (TypeError, ValueError, RecursionError):
        return 0


def _duplicate_replacement(value: Any) -> Any:
    """Keep the result field's container shape while dropping its duplicate."""
    if isinstance(value, str):
        return TASK_OUTPUT_DUPLICATE_MARKER if value else value
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return None


def bound_task_output_value(value: Any, *, bound_strings: bool = False):
    """Return ``(bounded_value, changed)`` without mutating *value*.

    Strings are bounded at the root of a direct string response or recursively
    within ``output``/``result`` payloads.  Identical copies are reduced
    to one copy; different values are bounded independently.  Unchanged
    subtrees are reused so unrelated metadata survives verbatim.
    """
    if isinstance(value, str):
        if not bound_strings:
            return value, False
        bounded = truncate_utf8(value)
        return bounded, bounded != value

    if isinstance(value, dict):
        output = value.get("output", _MISSING)
        result = value.get("result", _MISSING)
        duplicate = (
            output is not _MISSING
            and result is not _MISSING
            and isinstance(result, (str, dict, list))
            and output.__class__ is result.__class__
            and output == result
            and _serialized_value_size(result) > TASK_FIELD_LIMIT_BYTES
            and _duplicate_replacement(result) != result
        )
        changed = False
        bounded_dict = {}
        for key, item in value.items():
            bounded_item, item_changed = bound_task_output_value(
                item,
                bound_strings=(
                    bound_strings
                    or key in TASK_OUTPUT_PAYLOAD_KEYS
                    or (key == "task" and isinstance(item, str))
                ),
            )
            bounded_dict[key] = bounded_item
            changed = changed or item_changed
        if duplicate and "output" in bounded_dict and "result" in bounded_dict:
            bounded_dict["result"] = _duplicate_replacement(result)
            changed = True
        return (bounded_dict if changed else value), changed

    if isinstance(value, list):
        changed = False
        bounded_items = []
        for item in value:
            bounded_item, item_changed = bound_task_output_value(
                item, bound_strings=bound_strings
            )
            bounded_items.append(bounded_item)
            changed = changed or item_changed
        return (bounded_items if changed else value), changed

    return value, False


def bound_tool_result_value(
    value: Any,
    *,
    limit: int = TOOL_RESULT_FIELD_LIMIT_BYTES,
    marker: str = TASK_OUTPUT_TRUNCATION_MARKER,
):
    """Return ``(bounded_value, changed)`` without mutating *value*.

    Bounds any string exceeding *limit* UTF-8 bytes recursively inside dicts
    and lists (for non-Task tools such as ``Read``, ``Grep``, ``Bash``,
    ``Glob``, and MCP tools).  Unchanged subtrees are reused so small tool
    results return ``(value, False)`` with no rewrite.
    """
    if isinstance(value, str):
        bounded = truncate_utf8(value, limit, marker)
        return bounded, bounded != value

    if isinstance(value, dict):
        changed = False
        bounded_dict = {}
        for key, item in value.items():
            bounded_item, item_changed = bound_tool_result_value(
                item, limit=limit, marker=marker
            )
            bounded_dict[key] = bounded_item
            changed = changed or item_changed
        return (bounded_dict if changed else value), changed

    if isinstance(value, list):
        changed = False
        bounded_items = []
        for item in value:
            bounded_item, item_changed = bound_tool_result_value(
                item, limit=limit, marker=marker
            )
            bounded_items.append(bounded_item)
            changed = changed or item_changed
        return (bounded_items if changed else value), changed

    return value, False


def _bound_tool_result_blocks(
    frame: dict,
    *,
    task_tool_ids: set[str] | None = None,
) -> bool:
    """Bound ``tool_result`` content blocks inside ``message.content`` or ``content``.

    Returns True if *frame* was mutated in place.  Task/TaskOutput/Agent tool
    results (matched by *task_tool_ids*) use ``TASK_FIELD_LIMIT_BYTES`` (32 KiB);
    all other tools use ``TOOL_RESULT_FIELD_LIMIT_BYTES`` (64 KiB).
    """
    ids = task_tool_ids or set()
    changed = False

    def _bound_block(block: Any) -> tuple[Any, bool]:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            return block, False
        if "content" not in block:
            return block, False
        tool_use_id = block.get("tool_use_id")
        is_task = isinstance(tool_use_id, str) and tool_use_id in ids
        limit = TASK_FIELD_LIMIT_BYTES if is_task else TOOL_RESULT_FIELD_LIMIT_BYTES
        content = block["content"]
        bounded_content, content_changed = bound_tool_result_value(
            content, limit=limit
        )
        if not content_changed:
            return block, False
        new_block = dict(block)
        new_block["content"] = bounded_content
        return new_block, True

    def _bound_container(container: dict) -> bool:
        content = container.get("content")
        if isinstance(content, dict):
            new_block, block_changed = _bound_block(content)
            if block_changed:
                container["content"] = new_block
                return True
            return False
        if isinstance(content, list):
            container_changed = False
            new_items = []
            for item in content:
                new_item, item_changed = _bound_block(item)
                new_items.append(new_item)
                container_changed = container_changed or item_changed
            if container_changed:
                container["content"] = new_items
                return True
        return False

    message = frame.get("message")
    if isinstance(message, dict) and "content" in message:
        if _bound_container(message):
            changed = True
    if "content" in frame:
        if _bound_container(frame):
            changed = True
    return changed


def _is_task_shaped(value: Any) -> bool:
    """Recognize Task/TaskOutput result shapes without rewriting other tools."""
    if isinstance(value, dict):
        if "task" in value:
            return True
        if any(key in value for key in ("retrieval_status", "task_id", "taskId")):
            return True
        # Some SDK/CLI versions put output or result at the result root, and
        # resumed streams may omit the earlier tool-use ID.  Only infer that
        # shape when it is large enough to be a bounding concern.
        return (
            ("output" in value or "result" in value)
            and _serialized_value_size(value) > TASK_FIELD_LIMIT_BYTES
        )
    if isinstance(value, list):
        return any(_is_task_shaped(item) for item in value)
    return False


def _content_blocks(frame: dict) -> list:
    message = frame.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if content is None:
        content = frame.get("content", [])
    if isinstance(content, dict):
        return [content]
    return content if isinstance(content, list) else []


def _record_task_tool_uses(frame: dict, task_tool_ids: set[str] | None) -> None:
    if task_tool_ids is None:
        return
    for block in _content_blocks(frame):
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        name = block.get("name")
        if not isinstance(name, str) or name not in _TASK_TOOL_NAMES:
            continue
        tool_use_id = block.get("id")
        if isinstance(tool_use_id, str):
            task_tool_ids.add(tool_use_id)


def _result_tool_ids(frame: dict) -> set[str]:
    ids: set[str] = set()
    parent_id = frame.get("parent_tool_use_id")
    if isinstance(parent_id, str):
        ids.add(parent_id)
    for block in _content_blocks(frame):
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        tool_use_id = block.get("tool_use_id")
        if isinstance(tool_use_id, str):
            ids.add(tool_use_id)
    return ids


def _serialize_frame(frame: dict) -> str:
    try:
        serialized = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        serialized.encode("utf-8")
        return serialized
    except UnicodeEncodeError:
        # Escaping lone surrogates keeps the returned line safe for a text
        # stdout stream.  Ordinary Unicode stays unescaped when possible.
        try:
            return json.dumps(frame, ensure_ascii=True, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError):
            raise FrameSanitizationError() from None
    except (TypeError, ValueError, RecursionError):
        raise FrameSanitizationError() from None


def _bound_oversized_value(value: Any, *, limit: int = TASK_FIELD_LIMIT_BYTES) -> Any:
    """Mirror claude_code._bound_oversized_task_output for raw stdout frames.

    Pass 1 bounds all strings to *limit* UTF-8 bytes while preserving smaller
    metadata.  If container/key overhead still exceeds ``FRAME_LIMIT_BYTES``,
    pass 2 clears string contents (``limit=0``) while keeping container shapes.
    """
    bounded, _ = bound_tool_result_value(value, limit=limit)
    if _serialized_value_size(bounded) <= FRAME_LIMIT_BYTES:
        return bounded
    bounded, _ = bound_tool_result_value(bounded, limit=0)
    if _serialized_value_size(bounded) <= FRAME_LIMIT_BYTES:
        return bounded
    raise FrameSanitizationError(
        "Claude response payload could not be bounded without changing its shape"
    )


def _bound_tool_payload(value: Any, *, is_task: bool) -> tuple[Any, bool]:
    """Bound a tool result or PostToolUse ``tool_response`` payload.

    For Task/TaskOutput/Agent payloads, deduplicates identical ``output``/
    ``result`` copies first, then bounds any remaining oversized strings (such
    as ``Agent``'s ``content``/``prompt``) to ``TASK_FIELD_LIMIT_BYTES``.
    Applies the oversized-metadata fallback if the bounded payload still
    exceeds ``FRAME_LIMIT_BYTES``.
    """
    if is_task:
        bounded, changed = bound_task_output_value(
            value, bound_strings=isinstance(value, str)
        )
        bounded_extra, extra_changed = bound_tool_result_value(
            bounded, limit=TASK_FIELD_LIMIT_BYTES
        )
        if extra_changed:
            bounded = bounded_extra
            changed = True
    elif isinstance(value, str) and _utf8_size(value) > TASK_FIELD_LIMIT_BYTES:
        bounded, changed = bound_task_output_value(value, bound_strings=True)
    else:
        bounded, changed = bound_tool_result_value(
            value, limit=TOOL_RESULT_FIELD_LIMIT_BYTES
        )
    if _serialized_value_size(bounded) > FRAME_LIMIT_BYTES:
        bounded = _bound_oversized_value(bounded, limit=TASK_FIELD_LIMIT_BYTES)
        changed = True
    return bounded, changed


def sanitize_ndjson_frame(line: str, *, task_tool_ids: set[str] | None = None) -> str:
    """Sanitize one complete NDJSON line, or raise a bounded frame error.

    Small unrelated lines are returned byte-for-byte.  Task tool-use IDs are
    tracked when available; Task-shaped results are also recognized so resumed
    streams that omit the earlier assistant frame are still protected.
    """
    raw_size = _utf8_size(line)
    if raw_size > MAX_RAW_FRAME_BYTES:
        raise FrameSanitizationError("Claude raw response frame exceeded the safety limit")

    # Small control/status frames do not need a second JSON parse.  Every
    # JSON-looking frame is parsed here, however: the SDK's tail handler logs
    # malformed JSON before its caller can normalize the error.
    stripped = line.lstrip()
    # Match the SDK's stdout parser: object frames are JSON; other lines
    # (including diagnostic output such as "[SandboxDebug]") are passthrough.
    looks_json = stripped.startswith("{")
    tokens = (
        "tool_use_result",
        "toolUseResult",
        "tool_result",
        "tool_use",
        "tool_response",
        "Task",
        "Agent",
    )
    if (
        raw_size <= FRAME_LIMIT_BYTES
        and not looks_json
        and not any(token in line for token in tokens)
    ):
        return line

    if not looks_json:
        if raw_size <= FRAME_LIMIT_BYTES:
            return line
        raise FrameSanitizationError("Claude non-JSON response frame exceeded the safety limit")
    try:
        frame = json.loads(line)
    except (TypeError, ValueError, RecursionError):
        raise FrameSanitizationError("Claude response frame was not valid JSON") from None
    if not isinstance(frame, dict):
        if raw_size <= FRAME_LIMIT_BYTES:
            return line
        raise FrameSanitizationError("Claude response frame exceeded the safety limit")

    _record_task_tool_uses(frame, task_tool_ids)
    result_keys = [key for key in ("tool_use_result", "toolUseResult") if key in frame]
    changed = False
    if result_keys:
        matching_tool = bool(_result_tool_ids(frame) & (task_tool_ids or set()))
        for key in result_keys:
            result = frame[key]
            try:
                is_task = matching_tool or _is_task_shaped(result)
                bounded, result_changed = _bound_tool_payload(result, is_task=is_task)
            except FrameSanitizationError:
                raise
            except (RecursionError, TypeError, ValueError):
                raise FrameSanitizationError("Claude tool payload could not be bounded") from None
            if result_changed:
                frame[key] = bounded
                changed = True

    if frame.get("type") == "control_request":
        request = frame.get("request")
        hook_input = request.get("input") if isinstance(request, dict) else None
        if (
            isinstance(request, dict)
            and request.get("subtype") == "hook_callback"
            and isinstance(hook_input, dict)
            and hook_input.get("hook_event_name") == "PostToolUse"
            and "tool_response" in hook_input
        ):
            tool_name = hook_input.get("tool_name")
            tool_response = hook_input["tool_response"]
            try:
                is_task = (
                    (isinstance(tool_name, str) and tool_name in _TASK_TOOL_NAMES)
                    or _is_task_shaped(tool_response)
                )
                bounded, resp_changed = _bound_tool_payload(
                    tool_response, is_task=is_task
                )
            except FrameSanitizationError:
                raise
            except (RecursionError, TypeError, ValueError):
                raise FrameSanitizationError(
                    "Claude PostToolUse tool_response could not be bounded"
                ) from None
            if resp_changed:
                hook_input["tool_response"] = bounded
                # Signal AutoSWE's PostToolUse hooks to still emit
                # updatedToolOutput so the CLI's context window is bounded too.
                hook_input["_autoswe_prebounded"] = True
                changed = True

    try:
        if _bound_tool_result_blocks(frame, task_tool_ids=task_tool_ids):
            changed = True
    except (RecursionError, TypeError, ValueError):
        raise FrameSanitizationError("Claude tool_result block could not be bounded") from None

    if changed:
        serialized = _serialize_frame(frame)
        if _utf8_size(serialized) > FRAME_LIMIT_BYTES:
            raise FrameSanitizationError("Claude sanitized response frame exceeded the safety limit")
        return serialized
    if raw_size > FRAME_LIMIT_BYTES:
        raise FrameSanitizationError("Claude response frame exceeded the safety limit")
    return line


class _SanitizingReceiveStream:
    """Async-text-stream adapter that sanitizes complete newline-delimited frames."""

    def __init__(self, stream, error_state: dict | None = None):
        self._stream = stream
        self._task_tool_ids: set[str] = set()
        self._error_state = error_state
        self.frame_error: FrameSanitizationError | None = None

    def __aiter__(self):
        return self._iterate_with_error_tracking()

    async def _iterate_with_error_tracking(self):
        try:
            async for chunk in self._iterate():
                yield chunk
        except FrameSanitizationError as e:
            self.frame_error = e
            if self._error_state is not None:
                self._error_state["frame_error"] = e
            raise

    async def _iterate(self):
        buffer = bytearray()
        async for chunk in self._stream:
            try:
                data = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
            except (TypeError, ValueError):
                raise FrameSanitizationError("Claude response stream contained invalid data") from None

            # Consume one complete line at a time.  In particular, do not extend
            # the buffer with an entire multi-line/oversized chunk before checking
            # its first line: the raw buffer then remains bounded even for a
            # hostile single-chunk stream.
            offset = 0
            while offset < len(data):
                newline = data.find(b"\n", offset)
                if newline < 0:
                    remaining = data[offset:]
                    if len(buffer) + len(remaining) > MAX_RAW_FRAME_BYTES:
                        raise FrameSanitizationError(
                            "Claude raw response frame exceeded the safety limit"
                        )
                    buffer.extend(remaining)
                    offset = len(data)
                    continue

                segment_end = newline + 1
                raw_line_size = len(buffer) + segment_end - offset - 1
                if raw_line_size > MAX_RAW_FRAME_BYTES:
                    raise FrameSanitizationError(
                        "Claude raw response frame exceeded the safety limit"
                    )
                buffer.extend(data[offset:segment_end])
                raw_line = bytes(buffer[:-1])
                buffer.clear()
                offset = segment_end
                try:
                    line = raw_line.decode("utf-8")
                except UnicodeDecodeError:
                    raise FrameSanitizationError("Claude response frame was not valid UTF-8") from None
                sanitized = sanitize_ndjson_frame(line, task_tool_ids=self._task_tool_ids)
                yield sanitized + "\n"

        if buffer:
            if len(buffer) > MAX_RAW_FRAME_BYTES:
                raise FrameSanitizationError("Claude raw response frame exceeded the safety limit")
            try:
                line = bytes(buffer).decode("utf-8")
            except UnicodeDecodeError:
                raise FrameSanitizationError("Claude response frame was not valid UTF-8") from None
            yield sanitize_ndjson_frame(line, task_tool_ids=self._task_tool_ids)

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close is not None:
            await close()


class _SanitizingTransport:
    """Delegate the SDK transport lifecycle and wrap only its stdout stream."""

    def __init__(self, inner):
        self._inner = inner
        self._wrapped = False
        self._frame_error: FrameSanitizationError | None = None
        self._error_state: dict[str, FrameSanitizationError] = {}

    async def connect(self) -> None:
        await self._inner.connect()
        if getattr(self._inner, "_stdout_stream", None) is None:
            self._frame_error = FrameSanitizationError(
                "Claude SDK transport did not expose a stdout stream"
            )
            await self._inner.close()
            raise self._frame_error
        self._wrap_stdout()

    def _wrap_stdout(self) -> None:
        if self._wrapped:
            return
        stream = getattr(self._inner, "_stdout_stream", None)
        if stream is None:
            self._frame_error = FrameSanitizationError(
                "Claude SDK transport did not expose a stdout stream"
            )
            raise self._frame_error
        if isinstance(stream, _SanitizingReceiveStream):
            self._wrapped = True
            return
        self._inner._stdout_stream = _SanitizingReceiveStream(stream, self._error_state)
        self._wrapped = True

    @property
    def frame_error(self) -> FrameSanitizationError | None:
        if self._frame_error is not None:
            return self._frame_error
        recorded = self._error_state.get("frame_error")
        if recorded is not None:
            return recorded
        stream = getattr(self._inner, "_stdout_stream", None)
        return getattr(stream, "frame_error", None)

    def read_messages(self):
        self._wrap_stdout()
        messages = self._inner.read_messages()
        # Keep duck-typed test/alternate transports that return a non-async
        # value working; real SDK transports return an async iterator.
        if not hasattr(messages, "__aiter__"):
            return messages
        return self._read_messages_safely(messages)

    async def _read_messages_safely(self, messages):
        """Normalize SDK JSON errors before Query's task reader sees them.

        ``Query._read_messages`` catches all ordinary exceptions, logs their
        text, and turns them into an error frame.  In particular,
        ``CLIJSONDecodeError`` contains the raw line.  Convert that error here
        to a generic, tracked frame error so neither path can expose it.
        """
        try:
            async for message in messages:
                yield message
        except Exception as e:
            if isinstance(e, FrameSanitizationError) or self._is_frame_json_error(e):
                error = FrameSanitizationError(
                    "Claude SDK response frame could not be decoded or bounded"
                )
                self._frame_error = error
                self._error_state["frame_error"] = error
                raise error from None
            raise

    def _is_frame_json_error(self, error: BaseException, seen: set[int] | None = None) -> bool:
        """Recognize SDK JSON/buffer failures, including wrapped failures."""
        if seen is None:
            seen = set()
        if id(error) in seen:
            return False
        seen.add(id(error))
        if error.__class__.__name__ in {
            "CLIJSONDecodeError",
            "SDKJSONDecodeError",
            "JSONDecodeError",
        }:
            return True
        try:
            from claude_agent_sdk._errors import CLIJSONDecodeError
        except (ImportError, AttributeError):
            CLIJSONDecodeError = None
        if CLIJSONDecodeError is not None and isinstance(error, CLIJSONDecodeError):
            return True
        try:
            message = str(error).lower()
        except Exception:
            message = ""
        if "maximum buffer size" in message or "json message exceeded" in message:
            return True
        children = list(getattr(error, "exceptions", ()) or ())
        context = error.__cause__ or error.__context__
        if context is not None:
            children.append(context)
        return any(self._is_frame_json_error(child, seen) for child in children)

    async def write(self, data: str):
        return await self._inner.write(data)

    async def close(self) -> None:
        stream = getattr(self._inner, "_stdout_stream", None)
        if isinstance(stream, _SanitizingReceiveStream):
            # Some SDK builds clear the process stream without closing it.
            with suppress(Exception):
                await stream.aclose()
        await self._inner.close()

    def is_ready(self) -> bool:
        return self._inner.is_ready()

    async def end_input(self) -> None:
        await self._inner.end_input()

    def __getattr__(self, name: str):
        # Keep compatibility with SDK transport methods added in later builds.
        return getattr(self._inner, name)


def make_sanitizing_transport(prompt, options):
    """Build the SDK subprocess transport with AutoSWE's raw-frame guard.

    The default transport receives a copied options object with the same
    stdio permission-prompt setting that the SDK applies for ``can_use_tool``.
    All other options (CLI path, env, resume/fork, and session position) are
    therefore forwarded unchanged.  AutoSWE does not configure ``session_store``,
    so the SDK's custom-transport resume-materialization bypass does not alter
    the CLI resume behavior.
    """
    try:
        from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
    except (ImportError, AttributeError):
        raise FrameSanitizationError("Claude SDK bounded transport is unavailable") from None

    configured_options = options
    if getattr(options, "can_use_tool", None):
        try:
            configured_options = replace(options, permission_prompt_tool_name="stdio")
        except (TypeError, ValueError):
            raise FrameSanitizationError("Claude SDK cannot configure bounded stdio transport") from None
    try:
        inner = SubprocessCLITransport(prompt=prompt, options=configured_options)
    except (TypeError, ValueError):
        raise FrameSanitizationError("Claude SDK bounded transport could not be constructed") from None
    return _SanitizingTransport(inner)
