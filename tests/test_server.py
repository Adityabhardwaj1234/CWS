"""HTTP surface: Anthropic compatibility + admin."""

from __future__ import annotations

import json

import httpx
import pytest

from claudebridge.server import Bridge, create_app
from claudebridge.transport.base import ChatEvent

from conftest import FakeTransport, sse_events


@pytest.fixture
async def client_factory(settings):
    created = []

    async def build(transport, **overrides):
        for key, value in overrides.items():
            setattr(settings, key, value)
        bridge = Bridge(settings, transport)
        await bridge.start()
        app = create_app(settings, bridge=bridge)
        app.state.bridge = bridge
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://bridge"
        )
        created.append((client, bridge))
        return client, bridge

    yield build
    for client, bridge in created:
        await client.aclose()
        await bridge.stop()


async def read_sse(response):
    chunks = []
    async for chunk in response.aiter_bytes():
        chunks.append(chunk.decode())
    return sse_events("".join(chunks))


def payload(**extra):
    body = {
        "model": "claude-sonnet-4-5-20250929",
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hello"}],
    }
    body.update(extra)
    return body


# --------------------------------------------------------------------------


async def test_health(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["accounts"]["total"] >= 1


async def test_models_endpoint(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/v1/models")
    assert res.status_code == 200
    body = res.json()
    ids = [m["id"] for m in body["data"]]
    assert "claude-sonnet-4-5-20250929" in ids
    assert body["has_more"] is False


async def test_models_single(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/v1/models/sonnet")
    assert res.status_code == 200
    assert res.json()["id"].startswith("claude-sonnet")
    res = await client.get("/v1/models/unknown-model")
    assert res.status_code == 200  # alias resolution never fails


async def test_non_stream_message(client_factory):
    client, _ = await client_factory(FakeTransport([["hi", " there"]]))
    res = await client.post("/v1/messages", json=payload())
    assert res.status_code == 200
    body = res.json()
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["content"] == [{"type": "text", "text": "hi there"}]
    assert body["stop_reason"] == "end_turn"
    assert body["usage"]["input_tokens"] > 0
    assert body["usage"]["output_tokens"] > 0


async def test_stream_message(client_factory):
    client, _ = await client_factory(FakeTransport([["Hello", " world"]]))
    async with client.stream("POST", "/v1/messages", json=payload(stream=True)) as res:
        assert res.headers["content-type"].startswith("text/event-stream")
        events = await read_sse(res)
    names = [n for n, _ in events]
    assert names[0] == "message_start"
    assert names[-1] == "message_stop"
    text = "".join(
        d["delta"].get("text", "") for n, d in events if n == "content_block_delta"
    )
    assert text == "Hello world"
    assert any(n == "content_block_stop" for n in names)
    assert any(n == "message_delta" for n in names)


async def test_stream_ends_with_tool_use(client_factory):
    payload_text = '<tool_calls>[{"name":"Read","input":{"file_path":"a.txt"}}]</tool_calls>'
    client, _ = await client_factory(FakeTransport([[payload_text]]))
    body = payload(
        stream=True,
        tools=[{"name": "Read", "description": "r",
                "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}}}],
    )
    async with client.stream("POST", "/v1/messages", json=body) as res:
        events = await read_sse(res)
    starts = [d["content_block"] for n, d in events if n == "content_block_start"]
    assert any(s["type"] == "tool_use" and s["name"] == "Read" for s in starts)
    delta_frames = [d for n, d in events if n == "content_block_delta"]
    assert json.loads(delta_frames[-1]["delta"]["partial_json"]) == {"file_path": "a.txt"}
    assert [d for n, d in events if n == "message_delta"][0]["delta"]["stop_reason"] == "tool_use"


async def test_non_stream_tool_use(client_factory):
    payload_text = '<tool_calls>[{"name":"Bash","input":{"command":"ls"}}]</tool_calls>'
    client, _ = await client_factory(FakeTransport([[payload_text]]))
    res = await client.post("/v1/messages", json=payload())
    body = res.json()
    assert body["stop_reason"] == "tool_use"
    tool = body["content"][-1]
    assert tool["type"] == "tool_use" and tool["name"] == "Bash"
    assert tool["input"] == {"command": "ls"}


async def test_count_tokens(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.post(
        "/v1/messages/count_tokens",
        json={"messages": [{"role": "user", "content": "hello world"}], "system": "be nice"},
    )
    assert res.status_code == 200
    assert res.json()["input_tokens"] > 0


async def test_beta_query_param_is_ignored(client_factory):
    client, _ = await client_factory(FakeTransport([["ok"]]))
    res = await client.post("/v1/messages?beta=true", json=payload())
    assert res.status_code == 200


async def test_auth_token_enforced(client_factory):
    client, _ = await client_factory(FakeTransport([["ok"]]), auth_token="secret")
    assert (await client.post("/v1/messages", json=payload())).status_code == 401
    ok = await client.post("/v1/messages", json=payload(), headers={"x-api-key": "secret"})
    assert ok.status_code == 200
    ok = await client.post(
        "/v1/messages", json=payload(), headers={"authorization": "Bearer secret"}
    )
    assert ok.status_code == 200
    health = await client.get("/health")
    assert health.status_code == 200  # health is always open


async def test_bad_json(client_factory):
    client, _ = await client_factory(FakeTransport([["ok"]]))
    res = await client.post("/v1/messages", content=b"{nope", headers={"content-type": "application/json"})
    assert res.status_code == 400
    assert res.json()["type"] == "error"


async def test_missing_messages(client_factory):
    client, _ = await client_factory(FakeTransport([["ok"]]))
    res = await client.post("/v1/messages", json={"model": "claude-sonnet-4-5-20250929"})
    assert res.status_code == 400


async def test_engine_error_becomes_529(client_factory):
    from claudebridge.transport.base import TransportError

    client, bridge = await client_factory(FakeTransport([TransportError("nope", kind="http")]))
    # remove the auto-created mock account so nothing can serve
    for account in bridge.store.all():
        await bridge.store.remove(account.id)
    res = await client.post("/v1/messages", json=payload())
    assert res.status_code == 529
    assert res.json()["error"]["type"] in ("overloaded_error", "api_error")


async def test_stream_error_event(client_factory):
    from claudebridge.transport.base import TransportError

    client, bridge = await client_factory(FakeTransport([TransportError("nope", kind="http")]))
    for account in bridge.store.all():
        await bridge.store.remove(account.id)
    async with client.stream("POST", "/v1/messages", json=payload(stream=True)) as res:
        events = await read_sse(res)
    assert events[-1][0] == "error"


async def test_admin_state(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/admin/api/state")
    assert res.status_code == 200
    body = res.json()
    assert "accounts" in body and "models" in body and "stats" in body
    assert isinstance(body["models"]["items"], list)


async def test_admin_page_renders(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/admin")
    assert res.status_code == 200
    assert "claudebridge" in res.text
    assert "__PORT__" not in res.text


async def test_root_redirects_to_admin(client_factory):
    client, _ = await client_factory(FakeTransport([["x"]]))
    res = await client.get("/", follow_redirects=False)
    assert res.status_code in (307, 302)
    assert res.headers["location"] == "/admin"


async def test_disable_account_endpoint(client_factory):
    client, bridge = await client_factory(FakeTransport([["x"]]))
    account = bridge.store.all()[0]
    res = await client.post(f"/admin/api/accounts/{account.id}/disabled", json={"disabled": True})
    assert res.status_code == 200
    assert bridge.store.get(account.id).disabled is True


async def test_set_backend_endpoint(client_factory):
    client, bridge = await client_factory(FakeTransport([["x"]]))
    res = await client.post("/admin/api/backend", json={"backend": "mock"})
    assert res.status_code == 200
    assert bridge.engine.transport.name == "mock"
