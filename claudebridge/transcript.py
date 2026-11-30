"""Turn Anthropic Messages-API payloads into a single claude.ai web prompt.

The web chat only takes one text box, so the whole conversation (system prompt,
tool catalogue, history, tool results) is rendered into a tagged transcript the
model can follow. When a conversation is reused, only the *new* tail is sent.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

from .toolproto import protocol_header

# Rough token estimate - good enough for the usage counters Claude Code shows.
def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    return max(1, int(len(text) / 3.6))


# --------------------------------------------------------------------------
# Content helpers
# --------------------------------------------------------------------------


def system_text(system: Any) -> str:
    if not system:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts: list[str] = []
        for block in system:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "\n\n".join(p for p in parts if p)
    return str(system)


def _block_text(block: Any, max_chars: int) -> str:
    if isinstance(block, str):
        return _clip(block, max_chars)
    if not isinstance(block, dict):
        return str(block)
    btype = block.get("type")
    if btype == "text":
        return _clip(str(block.get("text", "")), max_chars)
    if btype in ("image", "image_url"):
        src = block.get("source") or {}
        media = src.get("media_type", "image") if isinstance(src, dict) else "image"
        return f"[image {media} attached]"
    if btype == "document":
        return "[document attached]"
    if btype == "thinking":
        return ""  # web chat does not expose chain of thought
    if btype == "redacted_thinking":
        return ""
    return json.dumps(block, ensure_ascii=False)[:max_chars]


def _clip(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head
    omitted = len(text) - limit
    return (
        text[:head]
        + f"\n...[truncated {omitted} chars]...\n"
        + (text[-tail:] if tail else "")
    )


def render_tool_result(block: dict[str, Any], max_chars: int) -> str:
    content = block.get("content")
    if isinstance(content, list):
        body = "\n".join(_block_text(b, max_chars) for b in content)
    elif content is None:
        body = ""
    else:
        body = _clip(str(content), max_chars)
    is_error = block.get("is_error")
    attrs = f'id="{block.get("tool_use_id", "")}"'
    if is_error:
        attrs += ' error="true"'
    return f"<tool_result {attrs}>\n{body}\n</tool_result>"


def render_message(msg: dict[str, Any], max_result_chars: int = 12_000) -> str:
    role = msg.get("role", "user")
    content = msg.get("content")
    chunks: list[str] = []
    if isinstance(content, str):
        chunks.append(_clip(content, max_result_chars))
    elif isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                chunks.append(render_tool_result(block, max_result_chars))
            elif isinstance(block, dict) and block.get("type") == "tool_use":
                chunks.append(
                    f'<tool_use name="{block.get("name", "")}" id="{block.get("id", "")}">'
                    + json.dumps(block.get("input", {}), ensure_ascii=False)
                    + "</tool_use>"
                )
            else:
                text = _block_text(block, max_result_chars)
                if text:
                    chunks.append(text)
    else:
        chunks.append(str(content))
    body = "\n".join(c for c in chunks if c)
    tag = "assistant_turn" if role == "assistant" else "user_turn"
    return f"<{tag}>\n{body}\n</{tag}>"


# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------


def render_tools(tools: Iterable[dict[str, Any]] | None, max_desc: int = 900) -> str:
    if not tools:
        return ""
    compact: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name") or tool.get("function", {}).get("name")
        if not name:
            continue
        schema = tool.get("input_schema") or tool.get("parameters") or {"type": "object"}
        desc = str(tool.get("description") or "")
        if len(desc) > max_desc:
            desc = desc[:max_desc].rstrip() + "..."
        entry: dict[str, Any] = {"name": name}
        if desc:
            entry["description"] = desc
        entry["input_schema"] = schema
        compact.append(entry)
    return json.dumps(compact, separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------
# Prompt assembly
# --------------------------------------------------------------------------


def _history_block(
    messages: list[dict[str, Any]], max_result_chars: int, budget: int
) -> tuple[str, int]:
    """Render as many *recent* messages as fit in ``budget`` characters."""
    rendered: list[str] = []
    used = 0
    dropped = 0
    for msg in reversed(messages):
        piece = render_message(msg, max_result_chars) + "\n"
        if used + len(piece) > budget and rendered:
            dropped += 1
            continue
        rendered.append(piece)
        used += len(piece)
    rendered.reverse()
    text = "".join(rendered)
    if dropped:
        text = f"[earlier {dropped} messages omitted for length]\n" + text
    return text, used


TAIL_INSTRUCTION = (
    "Reply now with your next assistant turn. "
    "Write markdown text and/or end with a <tool_calls> block. Do not repeat the transcript."
)

CONTINUE_INSTRUCTION = (
    "Continue the task using the tool results above. "
    "Reply with your next assistant turn and/or another <tool_calls> block."
)


def build_prompt(
    *,
    messages: list[dict[str, Any]],
    system: Any = None,
    tools: list[dict[str, Any]] | None = None,
    mode: str = "full",
    delta_index: int = 0,
    max_history_chars: int = 180_000,
    max_tool_result_chars: int = 12_000,
    max_tool_description: int = 900,
    max_calls: int = 16,
) -> str:
    """Render a web-chat prompt.

    ``mode="full"``     - system + tools + the whole history + the last message.
    ``mode="delta"``    - only ``messages[delta_index:]`` (already-known history
                          lives in the web conversation).
    """
    if not messages:
        raise ValueError("messages must not be empty")

    if mode == "delta":
        tail = messages[delta_index:] or messages[-1:]
        body = "\n".join(
            render_message(m, max_tool_result_chars) for m in tail
        )
        return f"<current_turn>\n{body}\n</current_turn>\n\n{CONTINUE_INSTRUCTION}"

    *history, last = messages
    parts: list[str] = []

    parts.append("<bridge_protocol>\n" + protocol_header(max_calls) + "\n</bridge_protocol>")

    tools_text = render_tools(tools, max_tool_description)
    if tools_text:
        parts.append("<tools>\n" + tools_text + "\n</tools>")
    else:
        parts.append("<tools>\n[]\n</tools>\n(You have no tools for this turn: answer directly.)")

    sys_text = system_text(system)
    if sys_text:
        parts.append("<system>\n" + sys_text + "\n</system>")

    if history:
        # reserve room for everything that is not history
        fixed = sum(len(p) for p in parts) + 4000
        budget = max(8_000, max_history_chars - fixed)
        hist_text, _ = _history_block(history, max_tool_result_chars, budget)
        parts.append("<conversation>\n" + hist_text + "\n</conversation>")

    parts.append("<current_turn>\n" + render_message(last, max_tool_result_chars) + "\n</current_turn>")
    parts.append(TAIL_INSTRUCTION)
    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# Session fingerprinting
# --------------------------------------------------------------------------


def _canonical(messages: list[dict[str, Any]]) -> str:
    try:
        return json.dumps(messages, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return repr(messages)


def fingerprint(messages: list[dict[str, Any]], system: Any = None) -> str:
    h = hashlib.sha1()
    h.update(_canonical(messages).encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(system_text(system).encode("utf-8", "replace"))
    return h.hexdigest()


def session_key(
    messages: list[dict[str, Any]],
    system: Any,
    metadata: dict[str, Any] | None,
    header_session: str | None = None,
) -> str:
    """A stable id for one Claude Code session (used for sticky accounts)."""
    if header_session:
        return "hdr:" + header_session
    md = metadata or {}
    uid = md.get("user_id") or md.get("user_id_hash")
    if uid:
        return "uid:" + str(uid)
    if not messages:
        return "unknown"
    first = messages[0]
    seed = json.dumps(first, sort_keys=True, ensure_ascii=False, default=str)
    seed += system_text(system)[:2000]
    return "fp:" + hashlib.sha1(seed.encode("utf-8", "replace")).hexdigest()[:16]


def messages_prefix_len(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> int:
    """How many leading messages the two requests share."""
    n = 0
    for a, b in zip(previous, current):
        if _canonical(a) == _canonical(b):
            n += 1
        else:
            break
    return n
