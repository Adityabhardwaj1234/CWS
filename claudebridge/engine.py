"""The bridge engine: account rotation, conversation reuse, tool parsing.

``Engine.complete()`` is the single entry point used by the HTTP layer.
It yields semantic events which ``wire.MessageStream`` turns into Anthropic
SSE frames.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable

from .accounts import AccountStore
from .browser import BrowserManager
from .config import Settings
from .models import ModelCatalog
from .toolproto import ToolCall, ToolStreamParser
from .transcript import (
    build_prompt,
    estimate_tokens,
    fingerprint,
    session_key,
    system_text,
)
from .transport.base import ChatEvent, ModelTarget, TransportError

log = logging.getLogger("claudebridge.engine")


@dataclass
class RunEvent:
    kind: str  # text | tool | stop | error | meta
    text: str = ""
    tool: ToolCall | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class SessionState:
    key: str
    account_id: str = ""
    conversation_id: str = ""
    message_count: int = 0
    prefix_hash: str = ""
    last_hash: str = ""
    model_id: str = ""
    turns: int = 0
    updated: float = field(default_factory=time.time)


@dataclass
class Stats:
    requests: int = 0
    streamed: int = 0
    errors: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    last_request_at: float = 0.0
    last_latency: float = 0.0

    def public(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "streamed": self.streamed,
            "errors": self.errors,
            "tool_calls": self.tool_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "last_latency": round(self.last_latency, 2),
            "last_request_at": self.last_request_at,
        }


class Engine:
    def __init__(
        self,
        settings: Settings,
        store: AccountStore,
        browser: BrowserManager | None,
        catalog: ModelCatalog,
        transport,
    ) -> None:
        self.settings = settings
        self.store = store
        self.browser = browser
        self.catalog = catalog
        self.transport = transport
        self.sessions: dict[str, SessionState] = {}
        self.stats = Stats()
        self._recent: list[dict[str, Any]] = []
        self._inflight: dict[str, int] = {}

    # ------------------------------------------------------------------
    async def aclose(self) -> None:
        try:
            await self.transport.aclose()
        except Exception:
            pass
        if self.browser is not None:
            await self.browser.stop()

    # ------------------------------------------------------------------
    def _session(self, key: str) -> SessionState:
        state = self.sessions.get(key)
        if state is None:
            state = SessionState(key=key)
            self.sessions[key] = state
        state.updated = time.time()
        return state

    def prune_sessions(self) -> int:
        cutoff = time.time() - self.settings.session_ttl
        stale = [k for k, v in self.sessions.items() if v.updated < cutoff]
        for key in stale:
            self.sessions.pop(key, None)
        return len(stale)

    def log_turn(self, record: dict[str, Any]) -> None:
        record["at"] = time.time()
        self._recent.append(record)
        del self._recent[:-40]

    @property
    def recent(self) -> list[dict[str, Any]]:
        return list(reversed(self._recent))

    # ------------------------------------------------------------------
    def _model_for(self, requested: str | None):
        return self.catalog.resolve(requested)

    def _model_value(self, target, account):
        if target is None:
            return ModelTarget()
        if account is not None and account.model_override:
            return ModelTarget(account.model_override, account.model_override)
        return ModelTarget(target.id, target.display_name or target.id)

    # ------------------------------------------------------------------
    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: Any = None,
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        metadata: dict[str, Any] | None = None,
        header_session: str | None = None,
        max_tokens: int | None = None,
        stop_sequences: list[str] | None = None,
        tool_choice: Any = None,
    ) -> AsyncIterator[RunEvent]:
        if not messages:
            yield RunEvent("error", data={"message": "messages must not be empty"})
            return

        tools, tool_choice_hint = _apply_tool_choice(tools, tool_choice)
        stop_sequences = [s for s in (stop_sequences or []) if s]

        self.stats.requests += 1
        self.stats.last_request_at = time.time()
        started_at = time.time()

        if tool_choice_hint:
            system = _append_system(system, tool_choice_hint)
        system_text_value = system_text(system)
        key = session_key(messages, system, metadata, header_session)
        session = self._session(key)

        target = self._model_for(model)
        input_estimate = estimate_tokens(
            build_prompt(
                messages=messages,
                system=system,
                tools=tools,
                max_history_chars=self.settings.max_history_chars,
                max_tool_result_chars=self.settings.max_tool_result_chars,
                max_tool_description=self.settings.max_tool_description,
            )
        )
        self.stats.input_tokens += input_estimate

        request_hash = fingerprint(messages, system)
        tried: set[str] = set()
        emitted_text = False
        emitted_tool = False
        completed = False
        output_chars = 0
        emitted_chars = 0
        stop_buf = ""
        stop_reason = "end_turn"
        account = None
        error_messages: list[str] = []

        yield RunEvent("meta", data={"session": key, "input_tokens": input_estimate,
                                     "model": target.display_name if target else (model or "")})

        for attempt in range(max(1, self.settings.max_attempts)):
            account = self._choose_account(tried, session.account_id, target.id if target else "")
            if account is None:
                break
            tried.add(account.id)
            self._inflight[account.id] = self._inflight.get(account.id, 0) + 1
            await self.store.mark_used(account.id)

            # ---- conversation reuse decision ---------------------------
            reuse = False
            delta_index = 0
            if (
                self.settings.session_mode != "stateless"
                and session.account_id == account.id
                and session.message_count
            ):
                reuse = True
                delta_index = session.message_count
                if len(messages) == session.message_count:
                    # identical retry -> re-answer the last user turn
                    if request_hash != session.last_hash:
                        reuse = False
                    else:
                        delta_index = max(0, session.message_count - 1)
                elif len(messages) < session.message_count:
                    reuse = False
                else:
                    # the web conversation must have seen exactly this prefix
                    expected = _hash_prefix(messages, session.message_count, system_text_value)
                    if expected != session.prefix_hash:
                        reuse = False

            if reuse:
                # the web conversation already contains our own previous turns;
                # only the newest user/tool-result messages need to be sent
                while delta_index < len(messages) and messages[delta_index].get("role") == "assistant":
                    delta_index += 1
                if delta_index >= len(messages):
                    delta_index = len(messages) - 1

            mode = "delta" if reuse else "full"
            log.debug(
                "session %s: %s prompt (delta_index=%d, messages=%d, conv=%s)",
                key[:8], mode, delta_index, len(messages), bool(session.conversation_id),
            )
            prompt = build_prompt(
                messages=messages,
                system=system,
                tools=tools,
                mode=mode,
                delta_index=delta_index,
                max_history_chars=self.settings.max_history_chars,
                max_tool_result_chars=self.settings.max_tool_result_chars,
                max_tool_description=self.settings.max_tool_description,
                max_calls=self.settings.max_tool_calls_per_turn,
            )

            conversation = (
                {"conversation_id": session.conversation_id}
                if reuse and session.conversation_id
                else None
            )
            model_value = self._model_value(target, account)

            parser = ToolStreamParser()
            attempt_text = False
            attempt_tool = False
            attempt_chars = 0
            conv_id = session.conversation_id if reuse else ""
            try:
                stream = self.transport.send(
                    account.id,
                    prompt,
                    model=model_value,
                    conversation=conversation,
                    new_conversation=not reuse,
                    timeout=self.settings.request_timeout,
                )
                async for event in self._timed(stream):
                    if event.kind == "meta":
                        conv_id = event.data.get("conversation_id") or conv_id
                        continue
                    if event.kind == "limit":
                        reset_at = event.data.get("reset_at")
                        reason = str(event.data.get("reason") or "usage limit reached")
                        await self.store.mark_limited(account.id, reset_at, reason)
                        self.log_turn(
                            {
                                "session": key,
                                "account": account.name,
                                "event": "limit",
                                "reason": reason,
                            }
                        )
                        if not emitted_text and not emitted_tool:
                            raise _QuotaRotation(reason)
                        stop_reason = "end_turn"
                        yield RunEvent("stop", data={"stop_reason": stop_reason})
                        return
                    if event.kind == "text":
                        if stop_reason in ("stop_sequence", "max_tokens"):
                            continue
                        for kind, payload in parser.feed(event.text):
                            if kind == "text":
                                if payload:
                                    attempt_text = True
                                    emitted_text = True
                                    out, hit = _scan_stop(payload, stop_sequences, stop_buf)
                                    stop_buf = "" if hit else _pending_tail(out, stop_sequences)
                                    text = out[: len(out) - len(stop_buf)] if stop_buf else out
                                    if text:
                                        emitted_chars += len(text)
                                        attempt_chars += len(text)
                                        yield RunEvent("text", text=text)
                                    if hit:
                                        stop_reason = "stop_sequence"
                                        break
                                    if max_tokens and emitted_chars >= max_tokens * 3.6:
                                        stop_reason = "max_tokens"
                                        break
                            else:
                                attempt_tool = True
                                emitted_tool = True
                                self.stats.tool_calls += 1
                                yield RunEvent("tool", tool=payload)
                        continue
                    if event.kind == "done":
                        if stop_buf and stop_reason != "stop_sequence":
                            attempt_chars += len(stop_buf)
                            yield RunEvent("text", text=stop_buf)
                            stop_buf = ""
                        break

                for kind, payload in parser.close():
                    if kind == "text":
                        if payload:
                            attempt_text = True
                            emitted_text = True
                            attempt_chars += len(payload)
                            yield RunEvent("text", text=payload)
                    else:
                        attempt_tool = True
                        emitted_tool = True
                        self.stats.tool_calls += 1
                        yield RunEvent("tool", tool=payload)

                # success bookkeeping
                output_chars += attempt_chars
                completed = True
                session.account_id = account.id
                session.conversation_id = conv_id or session.conversation_id
                session.message_count = len(messages)
                session.prefix_hash = _hash_prefix(messages, len(messages), system_text_value)
                session.last_hash = request_hash
                session.model_id = target.id if target else ""
                session.turns += 1
                self.stats.output_tokens += max(1, int(attempt_chars / 3.6))
                await self.store.mark_ok(
                    account.id,
                    input_tokens=input_estimate,
                    output_tokens=max(1, int(attempt_chars / 3.6)),
                )
                self.stats.last_latency = time.time() - started_at
                self.log_turn(
                    {
                        "session": key,
                        "account": account.name,
                        "event": "ok",
                        "tokens": input_estimate,
                        "text": attempt_text,
                        "tools": attempt_tool,
                        "latency": round(self.stats.last_latency, 2),
                        "mode": mode,
                    }
                )
                break

            except _QuotaRotation as exc:
                error_messages.append(str(exc))
                if attempt + 1 >= self.settings.max_attempts or self.store.pick(
                    exclude=tried
                ) is None:
                    break
                session.account_id = ""
                session.conversation_id = ""
                session.message_count = 0
                continue

            except TransportError as exc:
                error_messages.append(f"{exc.kind}: {exc}")
                self.stats.errors += 1
                log.warning("transport error on %s: %s", account.name, exc)
                if exc.kind == "login":
                    await self.store.mark_needs_login(account.id, str(exc))
                elif exc.kind == "quota":
                    snapshot = getattr(exc, "quota", None)
                    if snapshot is not None:
                        await self.store.set_quota(account.id, snapshot.as_dict())
                    await self.store.mark_limited(account.id, exc.reset_at, str(exc))
                    wait = (exc.reset_at or 0) - time.time()
                    if not emitted_text and not emitted_tool and 0 < wait <= self.settings.wait_quota:
                        # the window reopens momentarily - waiting beats failing
                        log.info("quota resets in %.0fs, waiting for %s", wait, account.name)
                        await asyncio.sleep(wait + 1.0)
                        await self.store.update(account.id, status="ok", reason="", reset_at=0.0)
                        tried.discard(account.id)
                        session.account_id = ""
                        session.conversation_id = ""
                        session.message_count = 0
                        continue
                else:
                    await self.store.mark_failure(account.id, str(exc))
                self.log_turn(
                    {"session": key, "account": account.name, "event": "error", "reason": str(exc)}
                )
                if emitted_text or emitted_tool:
                    # nothing better to do than finish with what we streamed
                    break
                session.account_id = ""
                session.conversation_id = ""
                session.message_count = 0
                if attempt + 1 >= self.settings.max_attempts:
                    break
                continue

            except asyncio.CancelledError:
                raise

            except Exception as exc:  # noqa: BLE001 - browser crashes etc.
                error_messages.append(f"internal: {exc}")
                self.stats.errors += 1
                log.exception("unexpected transport failure on %s", account.name)
                try:
                    await self.store.mark_failure(account.id, f"internal: {exc}")
                except Exception:
                    pass
                if emitted_text or emitted_tool:
                    break
                session.account_id = ""
                session.conversation_id = ""
                session.message_count = 0
                if attempt + 1 >= self.settings.max_attempts:
                    break
                continue

            finally:
                self._inflight[account.id] = max(0, self._inflight.get(account.id, 1) - 1)

        if emitted_text or emitted_tool or completed:
            if emitted_tool:
                stop_reason = "tool_use"
            elif stop_reason not in ("stop_sequence", "max_tokens"):
                stop_reason = "end_turn"
            yield RunEvent("stop", data={"stop_reason": stop_reason})
            return

        summary = self.store.summary()
        if summary["total"] == 0:
            message = "no claude.ai accounts configured - run: python -m claudebridge accounts add"
        elif summary["usable"] == 0:
            detail = "; ".join(f"{a.name}:{a.status}" for a in self.store.all())
            message = f"all accounts are cooling down or need login ({detail})"
        else:
            message = "no account could serve the request"
        quota = None
        for acct in self.store.all():
            if acct.status == "limited" and isinstance(acct.meta.get("quota"), dict):
                quota = acct.meta["quota"]
        yield RunEvent(
            "error",
            data={"message": message, "detail": error_messages, "quota": quota},
        )

    # ------------------------------------------------------------------
    def _choose_account(self, tried: set[str], prefer: str, model_id: str):
        """Spread concurrent requests: prefer accounts that are not busy."""
        busy = {aid for aid, count in self._inflight.items() if count}
        account = self.store.pick(exclude=tried | busy, prefer=prefer, model=model_id)
        if account is None:
            account = self.store.pick(exclude=tried, prefer=prefer, model=model_id)
        return account

    async def _timed(self, stream: AsyncIterator[ChatEvent]) -> AsyncIterator[ChatEvent]:
        iterator = stream.__aiter__()
        first = True
        try:
            while True:
                timeout = (
                    self.settings.first_token_timeout if first else self.settings.request_timeout
                )
                try:
                    event = await asyncio.wait_for(iterator.__anext__(), timeout)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    raise TransportError(
                        "timed out waiting for claude.ai to respond", kind="timeout"
                    )
                if event.kind == "text":
                    first = False
                yield event
        finally:
            try:
                await iterator.aclose()  # type: ignore[attr-defined]
            except Exception:
                pass


# a quota reset this close is worth waiting out inside the request
SHORT_RESET_WAIT = 240.0


class _QuotaRotation(Exception):
    """Internal: switch account because the current one ran out of quota."""


def _hash_prefix(messages: list[dict[str, Any]], upto: int, system_text_value: str) -> str:
    h = hashlib.sha1()
    h.update(json.dumps(messages[:upto], sort_keys=True, default=str).encode("utf-8", "replace"))
    h.update(b"\x00")
    h.update(system_text_value.encode("utf-8", "replace"))
    return h.hexdigest()


def _apply_tool_choice(
    tools: list[dict[str, Any]] | None, choice: Any
) -> tuple[list[dict[str, Any]] | None, str]:
    """Translate ``tool_choice`` into a prompt hint (the web UI has no native one)."""
    if not tools:
        return tools, ""
    kind = ""
    name = ""
    if isinstance(choice, str):
        kind = choice
    elif isinstance(choice, dict):
        kind = str(choice.get("type") or "")
        name = str(choice.get("name") or (choice.get("tool") or {}).get("name") or "")

    if kind == "none" or choice is False:
        return [], "(You have no tools for this turn: answer directly.)"
    if kind == "any":
        return tools, "tool_choice: you MUST call at least one tool before answering."
    if kind in ("tool", "force") and name:
        return tools, f"tool_choice: you MUST call the tool `{name}` in this turn."
    return tools, ""


def _scan_stop(chunk: str, stop_sequences: list[str], pending: str) -> tuple[str, bool]:
    """Join *chunk* onto *pending* and report a stop-sequence hit.

    Returns the text to consider emitting and whether a stop sequence ended it.
    The caller keeps a trailing fragment that may still become a stop sequence.
    """
    if not stop_sequences:
        return chunk, False
    combined = pending + chunk
    cut = len(combined)
    for seq in stop_sequences:
        index = combined.find(seq)
        if index >= 0:
            cut = min(cut, index)
    return combined[:cut], cut < len(combined)


def _pending_tail(text: str, stop_sequences: list[str]) -> str:
    """Length-safe suffix of *text* that is a proper prefix of some stop sequence."""
    if not stop_sequences:
        return ""
    longest = 0
    for seq in stop_sequences:
        for size in range(min(len(seq) - 1, len(text)), longest, -1):
            if text.endswith(seq[:size]):
                longest = size
                break
    return text[len(text) - longest :] if longest else ""


def _append_system(system: Any, hint: str) -> Any:
    """Add a prompt hint to ``system`` whatever shape the client used."""
    joiner = chr(10) + chr(10)
    if not system:
        return hint
    if isinstance(system, str):
        return system + joiner + hint
    if isinstance(system, list):
        return [*system, {"type": "text", "text": hint}]
    return str(system) + joiner + hint