"""Engine orchestration: rotation, retries, sessions, tool parsing."""

from __future__ import annotations

import asyncio
import time

import pytest

from claudebridge.accounts import AccountStore
from claudebridge.engine import Engine
from claudebridge.models import FALLBACK_MODELS, ModelCatalog
from claudebridge.transport.base import ChatEvent, TransportError

from conftest import FakeTransport, collect

TOOLS = [
    {
        "name": "Read",
        "description": "read a file",
        "input_schema": {"type": "object", "properties": {"file_path": {"type": "string"}}},
    }
]


async def make(settings, transport, accounts=1):
    store = AccountStore(settings.accounts_file, quota_cooldown=3600, error_cooldown=5,
                         max_consecutive_failures=3)
    created = []
    for i in range(accounts):
        acct = await store.add(f"acct{i}")
        await store.update(acct.id, state_path=str(settings.data_dir / "fake.json"))
        created.append(acct)
    catalog = ModelCatalog(None)
    catalog.merge(FALLBACK_MODELS)
    engine = Engine(settings, store, None, catalog, transport)
    return engine, store, created


def kinds(events):
    return [e.kind for e in events]


def text(events):
    return "".join(e.text for e in events if e.kind == "text")


def tools(events):
    return [e.tool for e in events if e.kind == "tool"]


# --------------------------------------------------------------------------


async def test_text_only_completion(settings):
    transport = FakeTransport([["Hello", " ", "world"]])
    engine, store, [acct] = await make(settings, transport)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert kinds(events)[0] == "meta"
    assert kinds(events)[-1] == "stop"
    assert text(events) == "Hello world"
    assert events[-1].data["stop_reason"] == "end_turn"
    assert store.get(acct.id).requests == 1
    assert transport.calls[0]["new_conversation"] is True


async def test_tool_call_is_parsed_and_stop_reason_switched(settings):
    payload = '<tool_calls>[{"name":"Read","input":{"file_path":"a.txt"}}]</tool_calls>'
    transport = FakeTransport([["I will read it.\n" + payload]])
    engine, _, _ = await make(settings, transport)
    events = await collect(
        engine.complete(messages=[{"role": "user", "content": "read a.txt"}], tools=TOOLS)
    )
    assert text(events) == "I will read it.\n"
    calls = tools(events)
    assert len(calls) == 1 and calls[0].name == "Read"
    assert events[-1].data["stop_reason"] == "tool_use"
    assert engine.stats.tool_calls == 1


async def test_plain_text_containing_markdown_is_untouched(settings):
    transport = FakeTransport([["# Title\n\n```python\nprint('x')\n```\nDone."]])
    engine, _, _ = await make(settings, transport)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert "# Title" in text(events)
    assert "```python" in text(events)
    assert tools(events) == []


async def test_retry_on_transport_error_before_any_text(settings):
    transport = FakeTransport([TransportError("boom", kind="http"), ["recovered"]])
    engine, store, created = await make(settings, transport, accounts=2)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert text(events) == "recovered"
    assert kinds(events)[-1] == "stop"
    assert len(transport.calls) == 2
    assert transport.calls[0]["account_id"] != transport.calls[1]["account_id"]


async def test_quota_limit_rotates_to_the_next_account(settings):
    transport = FakeTransport(
        [[ChatEvent("limit", data={"reset_at": time.time() + 3600, "reason": "out"})], ["ok from B"]]
    )
    engine, store, created = await make(settings, transport, accounts=2)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert text(events) == "ok from B"
    assert store.get(created[0].id).status == "limited"
    assert transport.calls[1]["account_id"] == created[1].id


async def test_quota_after_text_finishes_instead_of_retrying(settings):
    transport = FakeTransport(
        [["partial answer", ChatEvent("limit", data={"reset_at": time.time() + 100})]]
    )
    engine, store, [acct] = await make(settings, transport)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert text(events) == "partial answer"
    assert kinds(events)[-1] == "stop"
    assert store.get(acct.id).status == "limited"


async def test_error_after_text_finishes_gracefully(settings):
    transport = FakeTransport([["partial", TransportError("died", kind="network")]])
    engine, _, _ = await make(settings, transport, accounts=2)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert text(events) == "partial"
    assert kinds(events)[-1] == "stop"
    assert len(transport.calls) == 1


async def test_login_error_marks_account(settings):
    transport = FakeTransport([TransportError("expired", kind="login", retryable=False), ["b"]])
    engine, store, created = await make(settings, transport, accounts=2)
    await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert store.get(created[0].id).status == "needs_login"


async def test_no_accounts_yields_helpful_error(settings):
    engine, _, _ = await make(settings, FakeTransport([["x"]]), accounts=0)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert kinds(events)[-1] == "error"
    assert "accounts add" in events[-1].data["message"]


async def test_all_accounts_limited_yields_error(settings):
    transport = FakeTransport(
        [
            [ChatEvent("limit", data={"reset_at": time.time() + 3600})],
            [ChatEvent("limit", data={"reset_at": time.time() + 3600})],
        ]
    )
    engine, store, created = await make(settings, transport, accounts=2)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert kinds(events)[-1] == "error"
    assert "cooling down" in events[-1].data["message"]


async def test_timeout_before_first_token_is_retried_then_errors(settings):
    settings.first_token_timeout = 0.05

    class Slow:
        name = "slow"

        async def send(self, account_id, prompt, **kw):
            yield ChatEvent("meta", data={})
            await asyncio.sleep(1.0)
            yield ChatEvent("text", "late")

        async def models(self, account_id):
            return []

        async def aclose(self):
            pass

    engine, _, _ = await make(settings, Slow())
    started = time.time()
    events = await collect(engine.complete(messages=[{"role": "user", "content": "hi"}]))
    assert time.time() - started < 2.0
    assert kinds(events)[-1] == "error"


# --------------------------------------------------------------------------
# conversation reuse
# --------------------------------------------------------------------------

FIRST = [
    {"role": "user", "content": "first question"},
]
SECOND = FIRST + [
    {"role": "assistant", "content": "answer one"},
    {"role": "user", "content": "second question"},
]


async def test_second_request_reuses_the_conversation_with_a_delta_prompt(settings):
    transport = FakeTransport([["answer one"], ["answer two"]])
    engine, _, _ = await make(settings, transport)

    await collect(engine.complete(messages=FIRST))
    await collect(engine.complete(messages=SECOND))

    first, second = transport.calls
    assert first["new_conversation"] is True
    assert second["new_conversation"] is False
    assert second["conversation"] == {}  # this fake transport reports no conversation id
    # the delta prompt must not re-send the older turns
    assert "first question" not in second["prompt"]
    assert "answer one" not in second["prompt"]
    assert "second question" in second["prompt"]


async def test_changed_history_starts_a_new_conversation(settings):
    transport = FakeTransport([["a"], ["b"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST))
    edited = [{"role": "user", "content": "DIFFERENT first question"}] + SECOND[1:]
    await collect(engine.complete(messages=edited))
    assert transport.calls[1]["new_conversation"] is True
    assert "DIFFERENT first question" in transport.calls[1]["prompt"]


async def test_identical_retry_reuses_conversation_without_duplicating(settings):
    transport = FakeTransport([["a"], ["b"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=SECOND))
    await collect(engine.complete(messages=SECOND))
    assert transport.calls[1]["new_conversation"] is False


async def test_account_rotation_forces_a_new_conversation(settings):
    transport = FakeTransport(
        [["one"], [ChatEvent("limit", data={"reset_at": time.time() + 60})], ["two"]]
    )
    engine, store, created = await make(settings, transport, accounts=2)
    await collect(engine.complete(messages=FIRST))
    await store.mark_limited(created[0].id, time.time() + 3600)
    await collect(engine.complete(messages=SECOND))
    assert transport.calls[-1]["account_id"] == created[1].id
    assert transport.calls[-1]["new_conversation"] is True
    assert "first question" in transport.calls[-1]["prompt"]


async def test_tool_loop_continuation(settings):
    tool_payload = '<tool_calls>[{"name":"Read","input":{"file_path":"a.txt"}}]</tool_calls>'
    transport = FakeTransport([[tool_payload], ["the file says hi"]])
    engine, _, _ = await make(settings, transport)

    first = await collect(engine.complete(messages=FIRST, tools=TOOLS))
    assert first[-1].data["stop_reason"] == "tool_use"
    tool_id = tools(first)[0].id

    followup = FIRST + [
        {"role": "assistant", "content": [{"type": "tool_use", "id": tool_id, "name": "Read",
                                           "input": {"file_path": "a.txt"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id,
                                      "content": "hi"}]},
    ]
    second = await collect(engine.complete(messages=followup, tools=TOOLS))
    assert text(second) == "the file says hi"
    assert second[-1].data["stop_reason"] == "end_turn"
    assert "hi" in transport.calls[1]["prompt"]
    assert transport.calls[1]["new_conversation"] is False


async def test_stateless_mode_always_sends_everything(settings):
    settings.session_mode = "stateless"
    transport = FakeTransport([["a"], ["b"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST))
    await collect(engine.complete(messages=SECOND))
    assert transport.calls[1]["new_conversation"] is True
    assert "first question" in transport.calls[1]["prompt"]


# --------------------------------------------------------------------------
# model plumbing
# --------------------------------------------------------------------------


async def test_default_model_is_resolved_to_sonnet(settings):
    transport = FakeTransport([["x"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST))
    model = transport.calls[0]["model"]
    assert model.id == "claude-sonnet-4-5-20250929"
    assert model.display_name == "Sonnet 4.5"


async def test_requested_model_alias(settings):
    transport = FakeTransport([["x"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST, model="opus"))
    assert transport.calls[0]["model"].id == "claude-opus-4-5-20251101"


async def test_account_model_override_wins(settings):
    transport = FakeTransport([["x"]])
    engine, store, [acct] = await make(settings, transport)
    await store.update(acct.id, model_override="claude-haiku-4-5-20251001")
    await collect(engine.complete(messages=FIRST, model="opus"))
    assert transport.calls[0]["model"].id == "claude-haiku-4-5-20251001"


async def test_stats_are_tracked(settings):
    transport = FakeTransport([["a" * 100]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST))
    assert engine.stats.requests == 1
    assert engine.stats.input_tokens > 0
    assert engine.stats.output_tokens > 0
    assert engine.stats.last_latency >= 0


async def test_session_pruning(settings):
    transport = FakeTransport([["a"]])
    engine, _, _ = await make(settings, transport)
    await collect(engine.complete(messages=FIRST))
    assert len(engine.sessions) == 1
    for state in engine.sessions.values():
        state.updated = time.time() - 10_000
    assert engine.prune_sessions() == 1
    assert engine.sessions == {}


# --------------------------------------------------------------------------
# concurrency
# --------------------------------------------------------------------------


async def test_concurrent_sessions_spread_across_accounts(settings):
    import asyncio

    class Slow:
        name = "slow"

        def __init__(self):
            self.accounts = []

        async def send(self, account_id, prompt, **kw):
            self.accounts.append(account_id)
            yield ChatEvent("meta", data={})
            await asyncio.sleep(0.15)
            yield ChatEvent("text", "ok")
            yield ChatEvent("done")

        async def models(self, account_id):
            return []

        async def aclose(self):
            pass

    transport = Slow()
    engine, store, created = await make(settings, transport, accounts=2)
    await asyncio.gather(
        collect(engine.complete(messages=[{"role": "user", "content": "one"}])),
        collect(engine.complete(messages=[{"role": "user", "content": "two"}])),
    )
    assert len(transport.accounts) == 2
    assert len(set(transport.accounts)) == 2, "both requests used the same account"
    assert engine._inflight == {created[0].id: 0, created[1].id: 0}


async def test_limited_account_recovers_after_reset(settings):
    from claudebridge.accounts import STATUS_OK

    transport = FakeTransport([["a"], ["b"]])
    engine, store, [acct] = await make(settings, transport)
    await store.mark_limited(acct.id, time.time() + 0.05)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "x"}]))
    assert kinds(events)[-1] == "error"
    await asyncio.sleep(0.1)
    events = await collect(engine.complete(messages=[{"role": "user", "content": "x"}]))
    assert kinds(events)[-1] == "stop"
    assert store.get(acct.id).status == STATUS_OK
