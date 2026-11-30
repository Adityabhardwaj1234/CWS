"""Anthropic wire format: SSE frame sequence and JSON message shape."""

from __future__ import annotations

import json

from claudebridge.toolproto import ToolCall
from claudebridge.wire import MessageStream, error_body, new_message_id

from conftest import sse_events


def names(events):
    return [name for name, _ in events]


def test_message_id_format():
    assert new_message_id().startswith("msg_")
    assert len(new_message_id()) > 10


def test_text_only_sequence():
    stream = MessageStream("claude-sonnet-4-5", input_tokens=42)
    frames = []
    frames += stream.text("Hello")
    frames += stream.text(" there")
    frames += stream.finish()
    events = sse_events("".join(frames))

    assert names(events) == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    start = events[0][1]["message"]
    assert start["role"] == "assistant"
    assert start["usage"]["input_tokens"] == 42
    assert start["content"] == []

    assert events[1][1]["index"] == 0
    assert events[1][1]["content_block"] == {"type": "text", "text": ""}
    assert events[2][1]["delta"] == {"type": "text_delta", "text": "Hello"}
    assert events[-2][1]["delta"]["stop_reason"] == "end_turn"
    assert events[-2][1]["usage"]["output_tokens"] >= 1


def test_tool_use_sequence():
    stream = MessageStream("m")
    frames = stream.text("let me look")
    frames += stream.tool(ToolCall("Read", {"file_path": "a.txt"}))
    frames += stream.finish()
    events = sse_events("".join(frames))

    starts = [e for e in events if e[0] == "content_block_start"]
    assert len(starts) == 2
    assert starts[0][1]["index"] == 0
    assert starts[1][1]["index"] == 1
    assert starts[1][1]["content_block"]["type"] == "tool_use"
    assert starts[1][1]["content_block"]["name"] == "Read"
    assert starts[1][1]["content_block"]["input"] == {}

    deltas = [e for e in events if e[0] == "content_block_delta"]
    assert deltas[-1][1]["delta"]["type"] == "input_json_delta"
    assert json.loads(deltas[-1][1]["delta"]["partial_json"]) == {"file_path": "a.txt"}

    assert events[-2][1]["delta"]["stop_reason"] == "tool_use"
    assert names(events)[-2:] == ["message_delta", "message_stop"]


def test_multiple_tool_blocks_get_sequential_indices():
    stream = MessageStream("m")
    frames = stream.tool(ToolCall("Read", {"file_path": "a"}))
    frames += stream.tool(ToolCall("Bash", {"command": "ls"}))
    frames += stream.finish()
    events = sse_events("".join(frames))
    starts = [e[1]["index"] for e in events if e[0] == "content_block_start"]
    assert starts == [0, 1]


def test_text_after_tool_opens_a_new_text_block():
    stream = MessageStream("m")
    frames = stream.tool(ToolCall("Read", {"file_path": "a"}))
    frames += stream.text("done")
    frames += stream.finish()
    events = sse_events("".join(frames))
    starts = [e[1]["content_block"]["type"] for e in events if e[0] == "content_block_start"]
    assert starts == ["tool_use", "text"]
    assert stream.stop_reason == "tool_use"


def test_empty_text_deltas_are_ignored():
    stream = MessageStream("m")
    assert stream.text("") == []


def test_message_json_shape():
    stream = MessageStream("claude-sonnet-4-5", input_tokens=7)
    stream.text("hi")
    stream.tool(ToolCall("Read", {"file_path": "a"}))
    stream.finish()
    message = stream.message()
    assert message["type"] == "message"
    assert message["role"] == "assistant"
    assert message["stop_reason"] == "tool_use"
    assert message["stop_sequence"] is None
    assert message["usage"]["input_tokens"] == 7
    assert message["content"][0] == {"type": "text", "text": "hi"}
    assert message["content"][1]["type"] == "tool_use"
    assert json.dumps(message)


def test_error_frames():
    stream = MessageStream("m")
    events = sse_events("".join(stream.error("boom")))
    assert events[0][0] == "error"
    assert events[0][1]["error"] == {"type": "api_error", "message": "boom"}


def test_error_body_helper():
    body = error_body("nope", "authentication_error")
    assert body["error"]["type"] == "authentication_error"


def test_finish_without_content_still_terminates():
    stream = MessageStream("m")
    events = sse_events("".join(stream.finish()))
    assert names(events) == ["message_start", "message_delta", "message_stop"]
