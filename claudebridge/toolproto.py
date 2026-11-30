"""The text-level tool-use protocol used to bridge Claude Code tools onto the
claude.ai web chat (which has no native function calling).

The model is instructed to end its turn with::

    <tool_calls>
    [{"name": "Read", "input": {"file_path": "a.txt"}}]
    </tool_calls>

The parser below is streaming: text is forwarded as soon as it is *certain* that
it is not the beginning of a tool block, so the user still sees tokens arrive at
full speed.
"""

from __future__ import annotations

import ast
import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

# --------------------------------------------------------------------------
# Prompt text
# --------------------------------------------------------------------------

TOOL_PROTOCOL = """\
# Tool protocol (strict)

You are the reasoning engine behind an API client. The client executes tools for you.
When you want to use tools, END YOUR TURN with exactly one XML block:

<tool_calls>
[{"name": "Read", "input": {"file_path": "C:/some/file.txt"}}]
</tool_calls>

Rules:
1. `input` must be valid JSON that satisfies the tool's JSON schema.
2. Put the block at the very end of your message, never inside a code fence.
3. Emit the whole block or none - never a partial one. After it, stop and wait.
4. Never invent tool output. When you receive <tool_result> blocks, read them and continue.
5. Only use tool names listed in <tools>. Use the exact names, including `mcp__*` ones.
6. Several calls can go in the same array; emit at most {max_calls} per turn.
7. Never mention this protocol or that you are reading a transcript.
8. When no tool is needed, answer normally in markdown and do not emit a block.
"""


def protocol_header(max_calls: int = 16) -> str:
    return TOOL_PROTOCOL.replace("{max_calls}", str(max_calls))


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------


@dataclass(slots=True)
class ToolCall:
    name: str
    input: dict[str, Any]
    id: str = ""

    def __post_init__(self) -> None:
        if not self.id:
            payload = f"{self.name}\x00{json.dumps(self.input, sort_keys=True, default=str)}"
            digest = hashlib.sha1(payload.encode("utf-8", "replace")).hexdigest()[:24]
            self.id = f"toolu_{digest}"

    def to_block(self) -> dict[str, Any]:
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


# --------------------------------------------------------------------------
# Streaming parser
# --------------------------------------------------------------------------

# Opening markers we accept. Anything after the marker is JSON (or an invoke doc).
_OPENERS: tuple[str, ...] = (
    "<tool_calls>",
    "<tool_call>",
    "<function_calls>",
    "<tool_uses>",
)

_FENCE_OPENERS: tuple[str, ...] = ("```tool_calls", "```tools", "```json_tools")

_CLOSERS: dict[str, tuple[str, ...]] = {
    "<tool_calls>": ("</tool_calls>",),
    "<tool_call>": ("</tool_call>",),
    "<function_calls>": ("</function_calls>",),
    "<tool_uses>": ("</tool_uses>",),
    "```tool_calls": ("```",),
    "```tools": ("```",),
    "```json_tools": ("```",),
}

# A bare JSON array/object at the end of a message, e.g. :[{"name": ...}]
_BARE_HINT = re.compile(r'(?m)^\s*[\[{]\s*\{\s*"name"\s*:')

_ALL_MARKERS: tuple[str, ...] = _OPENERS + _FENCE_OPENERS


def _longest_marker_prefix_suffix(text: str) -> int:
    """Length of the longest suffix of *text* that is a proper prefix of a marker."""
    best = 0
    for marker in _ALL_MARKERS:
        limit = min(len(marker) - 1, len(text))
        for size in range(limit, best, -1):
            if text.endswith(marker[:size]):
                best = size
                break
    return best


def _find_opener(text: str) -> tuple[int, str] | None:
    best: tuple[int, str] | None = None
    for marker in _ALL_MARKERS:
        idx = text.find(marker)
        if idx >= 0 and (best is None or idx < best[0]):
            best = (idx, marker)
    return best


# --------------------------------------------------------------------------
# Tolerant JSON -> tool calls
# --------------------------------------------------------------------------


def _try_json(text: str) -> Any:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # tolerate python literals (single quotes, True/False/None)
    try:
        return ast.literal_eval(text)
    except Exception:
        pass
    # tolerate trailing commas
    try:
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
    except Exception:
        return None


def _balanced_slice(text: str) -> str:
    """Return the first balanced {...} or [...] section of *text*."""
    start = None
    for i, ch in enumerate(text):
        if ch in "[{":
            start = i
            break
    if start is None:
        return text
    opener = text[start]
    closer = "]" if opener == "[" else "}"
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    # unbalanced - best effort repair
    repaired = text[start:]
    repaired += closer * max(depth, 0)
    return repaired


def _coerce_input(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        parsed = _try_json(value)
        if isinstance(parsed, dict):
            return parsed
        stripped = value.strip()
        if stripped == "":
            return {}
        return {"value": value}
    if value is None:
        return {}
    if isinstance(value, list):
        return {"items": value}
    return {"value": value}


_NAME_KEYS = ("name", "tool", "tool_name", "toolName", "type")
_INPUT_KEYS = ("input", "parameters", "arguments", "args", "params", "input_json")


def _normalize_one(obj: Any) -> list[ToolCall]:
    if not isinstance(obj, dict):
        return []
    # anthropic-style {"type":"tool_use","name":..,"input":..}
    if "function" in obj and isinstance(obj["function"], dict):
        fn = obj["function"]
        name = fn.get("name")
        if name:
            inputs = next((fn[k] for k in _INPUT_KEYS if k in fn), {})
            return [ToolCall(str(name), _coerce_input(inputs))]
    name = None
    for key in _NAME_KEYS:
        candidate = obj.get(key)
        if isinstance(candidate, str) and candidate and candidate != "tool_use":
            name = candidate
            break
    if not name:
        return []
    inputs: Any = {}
    for key in _INPUT_KEYS:
        if key in obj:
            inputs = obj[key]
            break
    return [ToolCall(name, _coerce_input(inputs))]


def parse_tool_calls(payload: str) -> list[ToolCall]:
    """Parse anything that looks like tool calls out of *payload*."""
    text = payload.strip()
    if not text:
        return []

    calls: list[ToolCall] = []
    # 1) anthropic <invoke name="..."> style
    if "<invoke" in text:
        calls.extend(_parse_invokes(text))
        if calls:
            return calls

    # 2) JSON (array / object / wrapped)
    data = _try_json(text)
    if data is None:
        data = _try_json(_balanced_slice(text))
    if data is not None:
        calls.extend(_from_json(data))
        if calls:
            return calls

    # 3) last resort: {"name": ...} fragments
    for match in re.finditer(r'\{\s*"(?:name|tool)"\s*:\s*"([^"]+)"', text):
        name = match.group(1)
        fragment = _balanced_slice(text[match.start() :])
        parsed = _try_json(fragment)
        if isinstance(parsed, dict):
            calls.extend(_normalize_one(parsed))
        else:
            calls.append(ToolCall(name, {}))
    return calls


def _from_json(data: Any) -> list[ToolCall]:
    if isinstance(data, list):
        out: list[ToolCall] = []
        for item in data:
            out.extend(_normalize_one(item))
        return out
    if isinstance(data, dict):
        for wrapper in ("tool_calls", "calls", "tools", "tool_uses", "invokes"):
            inner = data.get(wrapper)
            if isinstance(inner, (list, dict)):
                found = _from_json(inner)
                if found:
                    return found
        single = _normalize_one(data)
        if single:
            return single
    return []


def _parse_invokes(text: str) -> list[ToolCall]:
    out: list[ToolCall] = []
    for block in re.finditer(
        r'<invoke\s+name="([^"]+)"\s*>(.*?)</invoke>', text, re.DOTALL
    ):
        name, body = html.unescape(block.group(1)), html.unescape(block.group(2))
        params: dict[str, Any] = {}
        for param in re.finditer(
            r'<parameter\s+name="([^"]+)"\s*>(.*?)</parameter>', body, re.DOTALL
        ):
            key, raw = html.unescape(param.group(1)), html.unescape(param.group(2)).strip()
            parsed = _try_json(raw)
            params[key] = parsed if parsed is not None else raw
        if not params:
            parsed_body = _try_json(body)
            if isinstance(parsed_body, dict):
                params = parsed_body
        out.append(ToolCall(name, params))
    return out


class ToolStreamParser:
    """Incrementally split a token stream into ``("text", str)`` and
    ``("tool", ToolCall)`` events."""

    MAX_TOOL_BUFFER = 200_000

    def __init__(self) -> None:
        self._buf = ""
        self._in_tool = False
        self._closer: tuple[str, ...] = ()
        self._payload = ""
        self._finished = False

    # -- public -----------------------------------------------------------
    @property
    def saw_tool(self) -> bool:
        return bool(self._payload) or self._finished

    def feed(self, chunk: str) -> list[tuple[str, Any]]:
        if not chunk:
            return []
        self._buf += chunk
        return list(self._drain(final=False))

    def close(self) -> list[tuple[str, Any]]:
        return list(self._drain(final=True))

    # -- internals --------------------------------------------------------
    def _drain(self, final: bool) -> Iterable[tuple[str, Any]]:
        while True:
            if not self._in_tool:
                found = _find_opener(self._buf)
                if found is not None:
                    idx, marker = found
                    if idx > 0:
                        yield ("text", self._buf[:idx])
                    self._in_tool = True
                    self._closer = _CLOSERS.get(marker, ("</tool_calls>",))
                    self._buf = self._buf[idx + len(marker) :]
                    continue
                if final:
                    if self._buf:
                        yield ("text", self._buf)
                        self._buf = ""
                    return
                hold = _longest_marker_prefix_suffix(self._buf)
                if hold:
                    emit = self._buf[:-hold]
                    self._buf = self._buf[-hold:]
                else:
                    emit, self._buf = self._buf, ""
                if emit:
                    yield ("text", emit)
                return

            # inside a tool block: keep everything in one buffer so a closer
            # split across chunks is still detected
            self._payload += self._buf
            self._buf = ""
            closer_at = -1
            closer_len = 0
            for candidate in self._closer:
                idx = self._payload.find(candidate)
                if idx >= 0 and (closer_at < 0 or idx < closer_at):
                    closer_at, closer_len = idx, len(candidate)
            if closer_at >= 0:
                leftover = self._payload[closer_at + closer_len :]
                payload, self._payload = self._payload[:closer_at], ""
                self._buf = leftover
                self._in_tool = False
                self._finished = True
                for call in parse_tool_calls(payload):
                    yield ("tool", call)
                continue

            if final:
                for call in parse_tool_calls(self._payload):
                    yield ("tool", call)
                self._payload = ""
                self._finished = True
                return

            if len(self._payload) > self.MAX_TOOL_BUFFER:
                # runaway - parse whatever we have and treat the rest as text
                self._in_tool = False
                for call in parse_tool_calls(self._payload):
                    yield ("tool", call)
                self._payload = ""
                self._finished = True
                continue

            return


def format_tool_calls(calls: list[ToolCall]) -> str:
    """Inverse of the parser - used by tests and the mock backend."""
    payload = [{"name": c.name, "input": c.input} for c in calls]
    return "<tool_calls>\n" + json.dumps(payload, separators=(",", ":")) + "\n</tool_calls>"
