"""Account pool: rotation, cooldowns, persistence."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from claudebridge.accounts import (
    STATUS_ERROR,
    STATUS_LIMITED,
    STATUS_NEEDS_LOGIN,
    STATUS_OK,
    Account,
    AccountStore,
)


@pytest.fixture
def store(tmp_path):
    return AccountStore(
        tmp_path / "accounts.json",
        quota_cooldown=3600,
        error_cooldown=30,
        max_consecutive_failures=3,
    )


async def test_add_list_remove(store):
    a = await store.add("work")
    b = await store.add("home")
    assert len(store) == 2
    assert a.id != b.id
    assert [x.name for x in store.all()] == ["work", "home"]
    assert await store.remove(a.id) is True
    assert len(store) == 1
    assert await store.remove("nope") is False


async def test_duplicate_names_are_disambiguated(store):
    a = await store.add("work")
    b = await store.add("work")
    assert a.name == "work"
    assert b.name == "work-2"


async def test_persistence_roundtrip(tmp_path):
    s1 = AccountStore(tmp_path / "accounts.json")
    acct = await s1.add("persisted", state_path="/tmp/x.json")
    await s1.mark_ok(acct.id, input_tokens=10, output_tokens=20)

    s2 = AccountStore(tmp_path / "accounts.json")
    loaded = s2.get(acct.id)
    assert loaded is not None
    assert loaded.name == "persisted"
    assert loaded.input_tokens == 10
    assert loaded.output_tokens == 20
    assert loaded.messages == 1


async def test_pick_prefers_sticky_account(store):
    a = await store.add("a")
    b = await store.add("b")
    picked = store.pick(prefer=b.id)
    assert picked.id == b.id


async def test_pick_balances_by_request_count(store):
    a = await store.add("a")
    b = await store.add("b")
    await store.mark_used(a.id)
    await store.mark_used(a.id)
    assert store.pick().id == b.id


async def test_limited_account_is_skipped_then_recovers(store):
    a = await store.add("a")
    b = await store.add("b")
    await store.mark_limited(a.id, time.time() + 60, "nope")
    assert store.pick().id == b.id
    assert store.get(a.id).status == STATUS_LIMITED
    # expiry
    await store.update(a.id, reset_at=time.time() - 1)
    assert store.get(a.id).status == STATUS_OK
    assert {a.id, b.id} == {x.id for x in store.all()}


async def test_failures_trip_the_circuit_breaker(store):
    a = await store.add("a")
    for _ in range(2):
        await store.mark_failure(a.id, "boom")
    assert store.get(a.id).status == STATUS_OK
    await store.mark_failure(a.id, "boom")
    assert store.get(a.id).status == STATUS_ERROR
    assert store.get(a.id).cooldown_left() > 0


async def test_success_resets_failure_streak(store):
    a = await store.add("a")
    await store.mark_failure(a.id, "x")
    await store.mark_failure(a.id, "x")
    await store.mark_ok(a.id)
    assert store.get(a.id).consecutive_failures == 0
    assert store.get(a.id).status == STATUS_OK


async def test_needs_login_blocks_selection(store):
    a = await store.add("a")
    await store.mark_needs_login(a.id, "expired")
    assert store.pick() is None
    assert store.get(a.id).status == STATUS_NEEDS_LOGIN


async def test_disabled_accounts_are_ignored(store):
    a = await store.add("a")
    await store.add("b")
    await store.update(a.id, disabled=True)
    assert store.pick().name == "b"
    assert store.summary()["usable"] == 1


async def test_exclude_is_respected(store):
    a = await store.add("a")
    b = await store.add("b")
    assert store.pick(exclude={a.id}).id == b.id
    assert store.pick(exclude={a.id, b.id}) is None


async def test_summary_counts(store):
    a = await store.add("a")
    b = await store.add("b")
    await store.mark_limited(a.id, time.time() + 100)
    await store.mark_needs_login(b.id)
    summary = store.summary()
    assert summary == {"total": 2, "usable": 0, "limited": 1, "needs_login": 1,
                       "next_reset_in": pytest.approx(summary["next_reset_in"])}
    assert 90 < summary["next_reset_in"] <= 100


async def test_public_view_hides_state_path(store, tmp_path):
    state = tmp_path / "state.json"
    state.write_text("{}")
    a = await store.add("a", state_path=str(state))
    public = a.public()
    assert "state_path" not in public
    assert public["has_state"] is True


async def test_concurrent_adds_are_safe(store):
    results = await asyncio.gather(*[store.add(f"a{i}") for i in range(20)])
    assert len({r.id for r in results}) == 20
    assert len(store.all()) == 20
    raw = json.loads(store.path.read_text())
    assert len(raw["accounts"]) == 20


async def test_store_handles_corrupt_file(tmp_path):
    path = tmp_path / "accounts.json"
    path.write_text("{not json")
    store = AccountStore(path)
    assert len(store) == 0
    await store.add("fresh")
    assert len(AccountStore(path)) == 1
