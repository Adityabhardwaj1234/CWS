"""Backend glue: claude.ai SSE shapes, limit detection, DOM diffing, auto-fallback."""

from __future__ import annotations

import time

import pytest

from claudebridge.transport import AutoTransport
from claudebridge.transport.base import ChatEvent, TransportError, detect_limit
from claudebridge.transport.dom import _diff
from claudebridge.transport.sse import event_from_object, parse_reset, split_sse


# --------------------------------------------------------------------------
# claude.ai stream shapes
# --------------------------------------------------------------------------


def test_split_sse_handles_data_prefix_and_events():
    raw = 'event: completion\ndata: {"type":"completion","completion":"Hi"}\n\ndata: [DONE]'
    objects = split_sse(raw)
    assert objects == [{"type": "completion", "completion": "Hi"}]


def test_split_sse_ignores_keepalive_comments():
    assert split_sse(": ping\ndata: {\"type\":\"message_stop\"}") == [{"type": "message_stop"}]


def test_completion_delta():
    events = event_from_object({"type": "completion", "completion": "hello"})
    assert events[0].kind == "text" and events[0].text == "hello"


def test_content_block_delta_shape():
    events = event_from_object(
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "x"}}
    )
    assert events[0].text == "x"


def test_stop_reason_ends_stream():
    events = event_from_object({"type": "completion", "completion": "", "stop_reason": "end_turn"})
    assert any(e.kind == "done" for e in events)


def test_message_limit_exceeded():
    events = event_from_object(
        {
            "type": "message_limit",
            "message_limit": {"type": "exceeded_limit", "resetsAt": "2025-06-01T12:00:00Z"},
        }
    )
    limit = [e for e in events if e.kind == "limit"][0]
    assert limit.data["reset_at"] == pytest.approx(1748779200.0, abs=5)


def test_message_limit_within_limit_is_ignored():
    events = event_from_object(
        {"type": "message_limit", "message_limit": {"type": "within_limit"}}
    )
    assert [e for e in events if e.kind == "limit"] == []


def test_error_object_becomes_meta_error():
    events = event_from_object({"type": "error", "error": {"message": "overloaded"}})
    assert events[0].kind == "meta" and events[0].data["error"] == "overloaded"


def test_message_stop_is_done():
    assert [e.kind for e in event_from_object({"type": "message_stop"})] == ["done"]


def test_parse_reset_relative_and_absolute():
    assert parse_reset(3600) > time.time()
    assert parse_reset("2030-01-01T00:00:00Z") == 1893456000.0


# --------------------------------------------------------------------------
# limit text detection
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "You are out of free messages until 5pm.",
        "Message limit reached. Your limit will reset at 3pm",
        "You've hit your limit for now",
        "Upgrade to continue chatting",
    ],
)
def test_limit_phrases_are_detected(text):
    hit, _ = detect_limit(text)
    assert hit is True


def test_normal_text_is_not_a_limit():
    hit, reset = detect_limit("Here is your answer: 42")
    assert hit is False and reset is None


def test_limit_reset_time_is_parsed():
    hit, reset = detect_limit("You are out of messages. Resets in 45 minutes")
    assert hit and reset and reset > time.time() + 2000


# --------------------------------------------------------------------------
# DOM diffing
# --------------------------------------------------------------------------


def test_diff_appends_only_new_text():
    assert _diff("Hello", "Hello world") == " world"
    assert _diff("", "abc") == "abc"
    assert _diff("same", "same") == ""


def test_diff_survives_markdown_rerender():
    old = "**bold** text here"
    new = "**bold** text here and more"
    assert _diff(old, new) == " and more"


def test_diff_handles_truncating_rerender():
    assert _diff("long text that changed", "long") == ""


# --------------------------------------------------------------------------
# auto transport fallback
# --------------------------------------------------------------------------


class StubApi:
    name = "api"

    def __init__(self, fail_with=None, text="api"):
        self.fail_with = fail_with
        self.text = text

    async def models(self, account_id):
        if self.fail_with:
            raise TransportError("nope", kind=self.fail_with)
        return []

    async def send(self, account_id, prompt, **kw):
        if self.fail_with:
            raise TransportError("nope", kind=self.fail_with)
        yield ChatEvent("meta", data={"conversation_id": "c1"})
        yield ChatEvent("text", self.text)
        yield ChatEvent("done")

    async def aclose(self):
        pass


class StubDom:
    name = "dom"

    def __init__(self, text="dom"):
        self.text = text

    async def models(self, account_id):
        return []

    async def send(self, account_id, prompt, **kw):
        yield ChatEvent("text", self.text)
        yield ChatEvent("done")

    async def aclose(self):
        pass


async def collect(agen):
    return [x async for x in agen]


async def test_auto_uses_api_when_it_works():
    transport = AutoTransport(StubApi(), StubDom())
    events = await collect(transport.send("a", "hi"))
    assert "".join(e.text for e in events) == "api"
    assert transport.mode == "api"


async def test_auto_falls_back_to_dom_on_protocol_error():
    transport = AutoTransport(StubApi(fail_with="protocol"), StubDom())
    events = await collect(transport.send("a", "hi"))
    assert "".join(e.text for e in events) == "dom"


async def test_auto_breaker_sticks_after_threshold():
    transport = AutoTransport(StubApi(fail_with="http"), StubDom(), threshold=1)
    for _ in range(2):
        await collect(transport.send("a", "hi"))
    assert transport.mode == "dom"


async def test_auto_does_not_fall_back_on_login_errors():
    transport = AutoTransport(StubApi(fail_with="login"), StubDom())
    with pytest.raises(TransportError):
        await collect(transport.send("a", "hi"))
    assert transport.mode == "api"


# --------------------------------------------------------------------------
# cumulative-vs-delta stream guard
# --------------------------------------------------------------------------


def test_delta_guard_passes_incremental_chunks():
    from claudebridge.transport.api import DeltaGuard

    guard = DeltaGuard()
    out = []
    for chunk in ["Hello", " there", "!", " How", " are you?"]:
        out.extend(guard.feed(chunk))
    assert "".join(out) == "Hello there! How are you?"
    assert guard.cumulative is False


def test_delta_guard_converts_cumulative_chunks():
    from claudebridge.transport.api import DeltaGuard

    guard = DeltaGuard()
    out = []
    for chunk in ["Hello", "Hello there", "Hello there!", "Hello there! Bye"]:
        out.extend(guard.feed(chunk))
    assert "".join(out) == "Hello there! Bye"
    assert guard.cumulative is True


def test_delta_guard_handles_empty():
    from claudebridge.transport.api import DeltaGuard

    assert DeltaGuard().feed("") == []
