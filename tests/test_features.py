"""Claude Code / Anthropic API feature coverage.

Everything here runs offline against the fake transport, so the wire contract is
verified without spending claude.ai quota.
"""

from __future__ import annotations

import json

import httpx
import pytest

from claudebridge import quota as quota_mod
from claudebridge.engine import Engine, _apply_tool_choice, _append_system, _pending_tail, _scan_stop
from claudebridge.models import ModelCatalog
from claudebridge.server import Bridge, create_app
from claudebridge.transport.base import ChatEvent, TransportError

from conftest import FakeTransport, sse_events

READ_TOOL = {
    "name": "Read",
    "description": "Read a file",
    "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
}


# --------------------------------------------------------------------------
# stop sequences / max_tokens / tool_choice helpers
# --------------------------------------------------------------------------


def test_scan_stop_splits_across_chunks():
    """A stop sequence split over two model chunks must still be caught."""
    text, hit = _scan_stop("Hel", ["STOP"], "")
    assert (text, hit) == ("Hel", False)
    pending = _pending_tail("Hel", ["STOP"])
    assert pending == ""

    text, hit = _scan_stop("lo ST", ["STOP"], pending)
    assert (text, hit) == ("lo ST", False)
    pending = _pending_tail("lo ST", ["STOP"])
    assert pending == "ST"

    text, hit = _scan_stop("OP rest", ["STOP"], pending)
    assert hit is True
    assert text == ""


def test_pending_tail_keeps_partial_marker():
    assert _pending_tail("abcST", ["STOP"]) == "ST"
    assert _pending_tail("abcS", ["STOP"]) == "S"
    assert _pending_tail("abc", ["STOP"]) == ""
    assert _pending_tail("abc", []) == ""


def test_apply_tool_choice_variants():
    assert _apply_tool_choice(None, {"type": "auto"}) == (None, "")
    tools = [READ_TOOL]
    assert _apply_tool_choice(tools, {"type": "none"})[0] == []
    _, hint = _apply_tool_choice(tools, {"type": "any"})
    assert "MUST call at least one tool" in hint
    _, hint = _apply_tool_choice(tools, {"type": "tool", "name": "Read"})
    assert "`Read`" in hint
    assert _apply_tool_choice(tools, {"type": "auto"})[1] == ""


def test_append_system_shapes():
    assert _append_system(None, "hint") == "hint"
    assert _append_system("sys", "hint").endswith("hint")
    blocks = _append_system([{"type": "text", "text": "sys"}], "hint")
    assert blocks[-1] == {"type": "text", "text": "hint"}


async def test_engine_stop_sequence_sets_stop_reason(settings):
    settings.max_attempts = 1
    transport = FakeTransport(script=[[ChatEvent("text", "Hello ST"), ChatEvent("text", "OP world")]])
    bridge = Bridge(settings, transport)
    await bridge.start()
    try:
        events = []
        async for event in bridge.engine.complete(
            messages=[{"role": "user", "content": "hi"}], stop_sequences=["STOP"]
        ):
            events.append(event)
    finally:
        await bridge.stop()
    text = "".join(e.text for e in events if e.kind == "text")
    stop = [e for e in events if e.kind == "stop"][-1]
    assert text == "Hello "
    assert stop.data["stop_reason"] == "stop_sequence"


async def test_engine_max_tokens_sets_stop_reason(settings):
    settings.max_attempts = 1
    transport = FakeTransport(script=[[ChatEvent("text", "x" * 200)]])
    bridge = Bridge(settings, transport)
    await bridge.start()
    try:
        events = []
        async for event in bridge.engine.complete(
            messages=[{"role": "user", "content": "hi"}], max_tokens=5
        ):
            events.append(event)
    finally:
        await bridge.stop()
    stop = [e for e in events if e.kind == "stop"][-1]
    assert stop.data["stop_reason"] == "max_tokens"


# --------------------------------------------------------------------------
# quota parsing
# --------------------------------------------------------------------------

QUOTA_BODY = json.dumps(
    {
        "type": "error",
        "error": {
            "type": "rate_limit_error",
            "message": json.dumps(
                {
                    "type": "exceeded_limit",
                    "resetsAt": 1_800_000_000,
                    "remaining": None,
                    "representativeClaim": "five_hour",
                    "windows": {
                        "5h": {"status": "exceeded_limit", "resets_at": 1_800_000_000, "utilization": 1.02},
                        "7d": {"status": "within_limit", "resets_at": 1_900_000_000, "utilization": 0.1},
                    },
                }
            ),
        },
    }
)


def test_parse_quota_reads_nested_message():
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    assert snapshot is not None
    assert snapshot.exhausted is True
    assert snapshot.window == "5h"
    assert snapshot.resets_at == 1_800_000_000
    assert "limit reached" in snapshot.describe()


def test_parse_quota_ignores_non_quota_bodies():
    assert quota_mod.parse_quota("") is None
    assert quota_mod.parse_quota("<html>Just a moment</html>") is None
    assert quota_mod.parse_quota('{"error": {"message": "boom"}}') is None


def test_quota_snapshot_roundtrip():
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    restored = quota_mod.QuotaSnapshot.from_dict(snapshot.as_dict())
    assert restored.window == "5h"
    assert restored.windows["7d"].utilization == pytest.approx(0.1)
    assert restored.exhausted is True


# --------------------------------------------------------------------------
# HTTP surface
# --------------------------------------------------------------------------


@pytest.fixture
async def client_factory(settings):
    created = []

    async def build(transport):
        bridge = Bridge(settings, transport)
        await bridge.start()
        app = create_app(settings, bridge=bridge)
        app.state.bridge = bridge
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge")
        created.append((client, bridge))
        return client, bridge

    yield build
    for client, bridge in created:
        await client.aclose()
        await bridge.stop()


def body(**extra):
    payload = {
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 512,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    }
    payload.update(extra)
    return payload


async def read_sse(response):
    raw = []
    async for chunk in response.aiter_bytes():
        raw.append(chunk.decode())
    return sse_events("".join(raw))


async def test_parallel_tool_calls_stream_two_blocks(client_factory):
    call = '<tool_calls>[{"name":"Read","input":{"file_path":"a"}},{"name":"Glob","input":{"pattern":"*"}}]</tool_calls>'
    transport = FakeTransport(script=[[ChatEvent("text", call)]])
    client, _ = await client_factory(transport)
    async with client.stream("POST", "/v1/messages", json=body(tools=[READ_TOOL])) as response:
        events = await read_sse(response)
    names = [
        data["content_block"]["name"]
        for name, data in events
        if name == "content_block_start" and data["content_block"]["type"] == "tool_use"
    ]
    assert names == ["Read", "Glob"]
    stop = [data for name, data in events if name == "message_delta"][-1]
    assert stop["delta"]["stop_reason"] == "tool_use"


async def test_tool_choice_none_removes_tools(client_factory):
    transport = FakeTransport(script=[["hi"]])
    client, bridge = await client_factory(transport)
    await client.post("/v1/messages", json=body(tools=[READ_TOOL], tool_choice={"type": "none"}, stream=False))
    assert "<tools>\n[]" in transport.calls[0]["prompt"]


async def test_tool_choice_forced_tool_hint(client_factory):
    transport = FakeTransport(script=[["hi"]])
    client, bridge = await client_factory(transport)
    await client.post(
        "/v1/messages",
        json=body(tools=[READ_TOOL], tool_choice={"type": "tool", "name": "Read"}, stream=False),
    )
    assert "MUST call the tool `Read`" in transport.calls[0]["prompt"]


async def test_image_and_thinking_blocks_survive(client_factory):
    transport = FakeTransport(script=[["ok"]])
    client, bridge = await client_factory(transport)
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "what is this"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
            ],
        }
    ]
    response = await client.post("/v1/messages", json=body(messages=messages, stream=False, thinking={"type": "enabled", "budget_tokens": 4000}))
    assert response.status_code == 200
    assert "[image image/png attached]" in transport.calls[0]["prompt"]


async def test_count_tokens_endpoint(client_factory):
    client, _ = await client_factory(FakeTransport())
    response = await client.post("/v1/messages/count_tokens", json=body(stream=False))
    assert response.status_code == 200
    assert response.json()["input_tokens"] > 0


async def test_get_single_model_and_unknown(client_factory):
    client, bridge = await client_factory(FakeTransport())
    await bridge.catalog.refresh_from(bridge.transport, [a.id for a in bridge.store.all()])
    known = await client.get("/v1/models/claude-sonnet-4-5-20250929")
    assert known.status_code == 200
    assert known.json()["type"] == "model"
    missing = await client.get("/v1/models/does-not-exist-at-all")
    # unknown ids fall back to the default model rather than 404
    assert missing.status_code in (200, 404)


async def test_cors_headers_present(client_factory):
    client, _ = await client_factory(FakeTransport())
    response = await client.get("/health", headers={"origin": "http://localhost:3000"})
    assert response.headers.get("access-control-allow-origin") == "*"


async def test_usage_endpoint_reports_quota(client_factory):
    transport = FakeTransport()
    client, bridge = await client_factory(transport)
    account = bridge.store.all()[0]
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    await bridge.store.set_quota(account.id, snapshot.as_dict())
    await bridge.store.mark_limited(account.id, snapshot.resets_at, "5h limit")
    data = (await client.get("/usage")).json()
    entry = data["accounts"][0]
    assert entry["quota"]["exhausted"] is True
    assert entry["quota"]["window"] == "5h"


async def test_quota_error_returns_429(client_factory):
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    error = TransportError("5-hour limit reached", kind="quota", reset_at=snapshot.resets_at, quota=snapshot)
    transport = FakeTransport(script=[[error] * 3])
    client, bridge = await client_factory(transport)
    response = await client.post("/v1/messages", json=body(stream=False))
    assert response.status_code == 429
    assert response.json()["error"]["type"] == "rate_limit_error"
    assert "retry-after" in response.headers


async def test_quota_error_in_stream_is_rate_limit_event(client_factory):
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    error = TransportError("5-hour limit reached", kind="quota", reset_at=snapshot.resets_at, quota=snapshot)
    transport = FakeTransport(script=[[error] * 3])
    client, bridge = await client_factory(transport)
    async with client.stream("POST", "/v1/messages", json=body()) as response:
        events = await read_sse(response)
    errors = [data for name, data in events if name == "error"]
    assert errors and errors[-1]["error"]["type"] == "rate_limit_error"


async def test_api_hello_probe(client_factory):
    client, _ = await client_factory(FakeTransport())
    assert (await client.get("/api/hello")).status_code == 200
    assert (await client.head("/api/hello")).status_code == 200


# --------------------------------------------------------------------------
# prompt robustness
# --------------------------------------------------------------------------


async def test_unicode_and_emoji_stream_intact(client_factory):
    transport = FakeTransport(script=[[ChatEvent("text", "héllo 😀 世界"), ChatEvent("text", " ✓")]])
    client, _ = await client_factory(transport)
    async with client.stream("POST", "/v1/messages", json=body()) as response:
        events = await read_sse(response)
    text = "".join(d["delta"].get("text", "") for n, d in events if n == "content_block_delta")
    assert text == "héllo 😀 世界 ✓"


async def test_huge_tool_description_is_trimmed(client_factory):
    transport = FakeTransport(script=[["ok"]])
    client, bridge = await client_factory(transport)
    big = dict(READ_TOOL, description="x" * 5000)
    await client.post("/v1/messages", json=body(tools=[big], stream=False))
    prompt = transport.calls[0]["prompt"]
    assert "x" * 4000 not in prompt          # trimmed
    assert '"name":"Read"' in prompt          # but kept


async def test_system_block_list_with_cache_control(client_factory):
    transport = FakeTransport(script=[["ok"]])
    client, _ = await client_factory(transport)
    system = [
        {"type": "text", "text": "first rule", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "second rule"},
    ]
    response = await client.post("/v1/messages", json=body(system=system, stream=False))
    assert response.status_code == 200
    prompt = transport.calls[0]["prompt"]
    assert "first rule" in prompt and "second rule" in prompt


async def test_tool_result_with_image_block(client_factory):
    transport = FakeTransport(script=[["ok"]])
    client, _ = await client_factory(transport)
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "screenshot it"}]},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "Screenshot", "input": {}}
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "captured"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}},
            ]}
        ]},
    ]
    response = await client.post("/v1/messages", json=body(messages=messages, stream=False))
    assert response.status_code == 200
    prompt = transport.calls[0]["prompt"]
    assert "captured" in prompt and "image/png" in prompt


async def test_requires_token_when_configured(client_factory, settings):
    transport = FakeTransport(script=[["ok"]])
    client, _ = await client_factory(transport)
    settings.auth_token = "secret"
    assert (await client.post("/v1/messages", json=body(stream=False))).status_code == 401
    ok = await client.post(
        "/v1/messages", json=body(stream=False), headers={"x-api-key": "secret"}
    )
    assert ok.status_code == 200
    bearer = await client.post(
        "/v1/messages", json=body(stream=False), headers={"authorization": "Bearer secret"}
    )
    assert bearer.status_code == 200


# --------------------------------------------------------------------------
# quota → account parking / waiting
# --------------------------------------------------------------------------


async def test_quota_parks_account_until_exact_reset(settings):
    settings.max_attempts = 1
    snapshot = quota_mod.parse_quota(QUOTA_BODY)
    error = TransportError("5-hour limit reached", kind="quota", reset_at=snapshot.resets_at, quota=snapshot)
    transport = FakeTransport(script=[[error]])
    bridge = Bridge(settings, transport)
    await bridge.start()
    try:
        async for _ in bridge.engine.complete(messages=[{"role": "user", "content": "hi"}]):
            pass
    finally:
        await bridge.stop()
    account = bridge.store.all()[0]
    assert account.status == "limited"
    assert account.reset_at == snapshot.resets_at
    assert account.meta["quota"]["exhausted"] is True


async def test_quota_reset_imminent_is_waited_out(settings):
    settings.max_attempts = 2
    import time as _time

    soon = _time.time() + 0.2
    error = TransportError("5-hour limit reached", kind="quota", reset_at=soon)
    transport = FakeTransport(script=[[error], ["recovered"]])
    bridge = Bridge(settings, transport)
    await bridge.start()
    try:
        events = []
        async for event in bridge.engine.complete(messages=[{"role": "user", "content": "hi"}]):
            events.append(event)
    finally:
        await bridge.stop()
    assert "".join(e.text for e in events if e.kind == "text") == "recovered"
    assert bridge.store.all()[0].status == "ok"


async def test_placeholder_api_key_with_bearer_token(client_factory, settings):
    """Claude Code sends a placeholder x-api-key plus the real bearer token."""
    transport = FakeTransport(script=[["ok"]])
    client, _ = await client_factory(transport)
    settings.auth_token = "real-token"
    response = await client.post(
        "/v1/messages",
        json=body(stream=False),
        headers={"x-api-key": "sk-ant-placeholder", "authorization": "Bearer real-token"},
    )
    assert response.status_code == 200
    wrong = await client.post(
        "/v1/messages",
        json=body(stream=False),
        headers={"x-api-key": "sk-ant-placeholder", "authorization": "Bearer nope"},
    )
    assert wrong.status_code == 401
