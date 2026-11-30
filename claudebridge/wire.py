"""Anthropic Messages-API wire format: SSE events and JSON accumulation."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from .toolproto import ToolCall


def new_message_id() -> str:
    return "msg_" + uuid.uuid4().hex[:24]


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class MessageStream:
    """Accumulates content blocks and (optionally) emits Anthropic SSE frames.

    The same object is used for streaming and non-streaming requests so both
    paths can never drift apart.
    """

    def __init__(self, model: str, *, message_id: str | None = None,
                 input_tokens: int = 0) -> None:
        self.model = model
        self.id = message_id or new_message_id()
        self.input_tokens = max(0, int(input_tokens))
        self.blocks: list[dict[str, Any]] = []
        self.stop_reason: str = "end_turn"
        self._open: int | None = None
        self._open_kind: str = ""
        self._sent_start = False
        self._pending: list[dict[str, Any]] = []
        self.output_chars = 0

    # ------------------------------------------------------------------
    def _start(self) -> list[str]:
        if self._sent_start:
            return []
        self._sent_start = True
        return [
            sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": self.id,
                        "type": "message",
                        "role": "assistant",
                        "model": self.model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": self.input_tokens, "output_tokens": 1},
                    },
                },
            )
        ]

    def _close_open(self) -> list[str]:
        if self._open is None:
            return []
        idx = self._open
        self._open = None
        self._open_kind = ""
        return [sse("content_block_stop", {"type": "content_block_stop", "index": idx})]

    # ------------------------------------------------------------------
    def text(self, delta: str) -> list[str]:
        if not delta:
            return []
        out = self._start()
        if self._open_kind != "text":
            out += self._close_open()
            index = len(self.blocks)
            self.blocks.append({"type": "text", "text": ""})
            self._open = index
            self._open_kind = "text"
            out.append(
                sse(
                    "content_block_start",
                    {
                        "type": "content_block_start",
                        "index": index,
                        "content_block": {"type": "text", "text": ""},
                    },
                )
            )
        self.blocks[self._open]["text"] += delta
        self.output_chars += len(delta)
        out.append(
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": self._open,
                    "delta": {"type": "text_delta", "text": delta},
                },
            )
        )
        return out

    def tool(self, call: ToolCall) -> list[str]:
        out = self._start()
        out += self._close_open()
        index = len(self.blocks)
        self.blocks.append(
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}
        )
        out.append(
            sse(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "tool_use",
                        "id": call.id,
                        "name": call.name,
                        "input": {},
                    },
                },
            )
        )
        partial = json.dumps(call.input, ensure_ascii=False)
        out.append(
            sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": partial},
                },
            )
        )
        out.append(sse("content_block_stop", {"type": "content_block_stop", "index": index}))
        self.stop_reason = "tool_use"
        self.output_chars += len(partial)
        return out

    def finish(self, stop_reason: str | None = None) -> list[str]:
        out = self._start()
        out += self._close_open()
        reason = stop_reason or self.stop_reason
        self.stop_reason = reason
        out.append(
            sse(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": reason, "stop_sequence": None},
                    "usage": {"output_tokens": self.output_tokens},
                },
            )
        )
        out.append(sse("message_stop", {"type": "message_stop"}))
        return out

    def error(self, message: str, error_type: str = "api_error") -> list[str]:
        return [
            sse(
                "error",
                {"type": "error", "error": {"type": error_type, "message": message}},
            )
        ]

    # ------------------------------------------------------------------
    @property
    def output_tokens(self) -> int:
        return max(1, int(self.output_chars / 3.6))

    def message(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "message",
            "role": "assistant",
            "model": self.model,
            "content": self.blocks,
            "stop_reason": self.stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
            },
        }


def error_body(message: str, error_type: str = "invalid_request_error") -> dict[str, Any]:
    return {"type": "error", "error": {"type": error_type, "message": message}}
