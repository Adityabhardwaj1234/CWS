"""SSE parser and helpers for claude.ai's own JSON event stream."""

from __future__ import annotations

import json
import time
from typing import Any

from .base import ChatEvent, detect_limit


def split_sse(raw: str) -> list[dict[str, Any]]:
    """Turn one raw ``\\n\\n`` separated SSE frame into JSON objects."""
    out: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith(":"):
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]":
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def parse_reset(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 1e9 else time.time() + float(value)
    text = str(value)
    try:
        from datetime import datetime

        cleaned = text.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return None


def event_from_object(obj: dict[str, Any]) -> list[ChatEvent]:
    """Map a claude.ai streaming object to zero or more ChatEvents."""
    events: list[ChatEvent] = []
    etype = obj.get("type") or ""

    limit_info = obj.get("message_limit")
    limit_state = ""
    if isinstance(limit_info, dict):
        state = limit_info.get("type") or ""
        limit_state = state
        if state in ("exceeded_limit", "limit_reached", "exceeded"):
            events.append(
                ChatEvent(
                    "limit",
                    data={
                        "reset_at": parse_reset(limit_info.get("resetsAt") or limit_info.get("resets_at")),
                        "reason": str(limit_info.get("message") or "message limit reached"),
                    },
                )
            )

    if etype in ("completion", "text_delta"):
        text = obj.get("completion")
        if text is None and isinstance(obj.get("delta"), dict):
            text = obj["delta"].get("text")
        if text:
            events.append(ChatEvent("text", text=str(text)))
        stop = obj.get("stop_reason")
        if stop:
            events.append(ChatEvent("done", data={"stop_reason": stop}))
    elif etype == "content_block_delta":
        delta = obj.get("delta") or {}
        text = delta.get("text") or delta.get("partial_json")
        if text:
            events.append(ChatEvent("text", text=str(text)))
    elif etype == "message_limit":
        if limit_state not in ("within_limit", "ok") and not any(e.kind == "limit" for e in events):
            events.append(ChatEvent("limit", data={"reset_at": parse_reset(obj.get("resetsAt"))}))
    elif etype in ("message_stop", "completion_end", "done"):
        events.append(ChatEvent("done"))
    elif etype == "error":
        err = obj.get("error") or {}
        message = err.get("message") if isinstance(err, dict) else str(err)
        events.append(ChatEvent("meta", data={"error": message or "stream error"}))
    return events


def text_limit_check(text: str) -> ChatEvent | None:
    hit, reset_at = detect_limit(text)
    if hit:
        return ChatEvent("limit", data={"reset_at": reset_at, "reason": "usage limit text detected"})
    return None
