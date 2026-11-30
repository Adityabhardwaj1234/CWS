"""Transport that calls claude.ai's internal chat endpoints from *inside* the
browser page, so cookies, Cloudflare clearance and TLS fingerprint are the
browser's own.

This is the fast path: structured SSE, no DOM scraping.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, AsyncIterator

from ..accounts import AccountStore
from ..browser import AccountPage, BrowserManager
from ..config import CLAUDE_AI_BASE, Settings
from ..models import normalize_models
from ..quota import parse_quota
from .base import ChatEvent, ModelInfo, ModelTarget, TransportError
from .sse import event_from_object, split_sse

log = logging.getLogger("claudebridge.transport.api")

# buffer polling cadence (seconds): tight while tokens flow, relaxed when quiet
POLL_FAST = 0.04
POLL_IDLE = 0.08
POLL_MAX = 0.3

# playwright passes a single argument, so the JS destructures the tuple
SEND_JS = """
([id, url, body]) => {
    window.__cbSend(id, url, body);
    return true;
}
"""

HELPER_JS = """
if (!window.__cbSend) {
    window.__cbQ = window.__cbQ || [];
    window.__cbPush = function (packet) { window.__cbQ.push(packet); };
    window.__cbDrain = function () { const out = window.__cbQ; window.__cbQ = []; return out; };
    window.__cbSend = async function (id, url, body) {
        try {
            const res = await fetch(url, {
                method: 'POST',
                credentials: 'include',
                headers: {
                    'content-type': 'application/json',
                    'accept': 'text/event-stream',
                    'anthropic-client-platform': 'web_claude_ai',
                },
                body: JSON.stringify(body),
            });
            if (!res.ok) {
                let text = '';
                try { text = (await res.text()).slice(0, 8000); } catch (e) {}
                window.__cbPush({
                    ch: id, k: 'http', status: res.status, body: text,
                    ra: res.headers.get('retry-after') || '',
                });
                return;
            }
            const reader = res.body.getReader();
            const decoder = new TextDecoder();
            let buf = '';
            for (;;) {
                const {done, value} = await reader.read();
                if (done) break;
                buf += decoder.decode(value, {stream: true});
                let idx;
                while ((idx = buf.indexOf('\\n\\n')) >= 0) {
                    const frame = buf.slice(0, idx);
                    buf = buf.slice(idx + 2);
                    window.__cbPush({ch: id, k: 'chunk', raw: frame});
                }
            }
            if (buf.trim()) window.__cbPush({ch: id, k: 'chunk', raw: buf});
            window.__cbPush({ch: id, k: 'eof'});
        } catch (err) {
            window.__cbPush({ch: id, k: 'err', message: String(err)});
        }
    };
}
"""

UUID_ZERO = "00000000-0000-4000-8000-000000000000"


class DeltaGuard:
    """Normalise a stream that may send cumulative text instead of deltas.

    claude.ai has shipped both conventions; this keeps the bridge correct
    either way without guessing twice.
    """

    def __init__(self) -> None:
        self.accum = ""
        self.cumulative = False

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        if not self.cumulative:
            if self.accum and len(chunk) > len(self.accum) and chunk.startswith(self.accum):
                self.cumulative = True
            else:
                self.accum += chunk
                return [chunk]
        if chunk.startswith(self.accum):
            delta = chunk[len(self.accum):]
            self.accum = chunk
        else:
            delta = chunk
            self.accum += chunk
        return [delta] if delta else []


class ApiTransport:
    name = "api"

    def __init__(self, browser: BrowserManager, store: AccountStore, settings: Settings) -> None:
        self.browser = browser
        self.store = store
        self.settings = settings
        self._orgs: dict[str, str] = {}
        self._models: dict[str, tuple[float, list[ModelInfo]]] = {}
        self._dom_transport = None
        self._ready_pages: set[int] = set()

    # ------------------------------------------------------------------
    async def aclose(self) -> None:
        self._models.clear()
        self._orgs.clear()

    # ------------------------------------------------------------------
    async def _holder(self, account_id: str) -> AccountPage:
        acct = self.store.get(account_id)
        if acct is None:
            raise TransportError(f"unknown account {account_id}", kind="protocol", retryable=False)
        if not acct.state_path:
            raise TransportError("account has no saved login", kind="login", retryable=False)
        holder = await self.browser.page(account_id, acct.state_path)
        if id(holder.page) not in self._ready_pages:
            await holder.page.add_init_script(HELPER_JS)
            try:
                await holder.page.evaluate(HELPER_JS)
            except Exception:
                pass
            self._ready_pages.add(id(holder.page))
        return holder

    # ------------------------------------------------------------------
    async def _ensure_origin(self, holder: AccountPage) -> None:
        page = holder.page
        stale = not (page.url or "").startswith(CLAUDE_AI_BASE)
        if stale:
            ok = await self.browser.navigate(page, f"{CLAUDE_AI_BASE}/new")
        else:
            ok = await self.browser.wait_for_challenge(page, timeout=8.0)
            if not ok:
                ok = await self.browser.navigate(page, f"{CLAUDE_AI_BASE}/new", attempts=2)
        if "/login" in (page.url or ""):
            raise TransportError("claude.ai session expired", kind="login", retryable=False)
        if not ok:
            raise TransportError(
                f"cloudflare challenge did not clear (url={page.url})", kind="network"
            )
        if not await self.browser.warm_api(page):
            if await self.browser.is_challenge_page(page):
                await self.browser.navigate(page, f"{CLAUDE_AI_BASE}/new", attempts=2)
                if not await self.browser.warm_api(page, timeout=8.0):
                    raise TransportError("cloudflare keeps challenging the API", kind="network")
        try:
            await page.evaluate(
                """() => {
                    for (const id of ['consent-accept', 'consent-reject']) {
                        const el = document.querySelector('[data-testid="' + id + '"]');
                        if (el && el.offsetParent !== null) { el.click(); return; }
                    }
                }"""
            )
        except Exception:
            pass
        # give the SPA a moment to be able to fetch with credentials
        try:
            await page.wait_for_function("document.readyState === 'complete'", timeout=15_000)
        except Exception:
            pass

    async def _org_id(self, holder: AccountPage) -> str:
        cached = self._orgs.get(holder.account_id)
        if cached:
            return cached
        # fastest and least Cloudflare-exposed: the lastActiveOrg cookie
        cookie_org = await self.browser.cookie(holder.context, "lastActiveOrg")
        if len(cookie_org) >= 32:
            self._orgs[holder.account_id] = cookie_org
            return cookie_org
        res = await self.browser.fetch_json(holder.page, "/api/organizations")
        status = res.get("status")
        data = res.get("data")
        snippet = str(res.get("text") or "")[:200]
        if status in (401, 403) or (status == 200 and not data):
            kind = "network" if self.browser.is_challenge_response(res) else "login"
            raise TransportError(
                f"cannot read organizations (status={status}): {snippet}",
                kind=kind,
                retryable=kind != "login",
            )
        if isinstance(data, list) and data:
            org = data[0].get("uuid") if isinstance(data[0], dict) else None
            if org:
                self._orgs[holder.account_id] = org
                return org
        raise TransportError(f"unexpected organizations payload: {res.get('text', '')[:200]}")

    # ------------------------------------------------------------------
    async def models(self, account_id: str) -> list[ModelInfo]:
        cached = self._models.get(account_id)
        if cached and time.time() - cached[0] < self.settings.models_cache_ttl:
            return cached[1]
        holder = await self._holder(account_id)
        async with holder.lock:
            await self._ensure_origin(holder)
            org = await self._org_id(holder)
        found: list[ModelInfo] = []
        for path in (
            f"/api/organizations/{org}/models",
            "/api/models",
            "/api/bootstrap",
        ):
            try:
                res = await self.browser.fetch_json(holder.page, path)
            except Exception:
                continue
            if res.get("status") != 200:
                continue
            models = normalize_models(res.get("data"), source="api")
            if models:
                found = models
                break
        if not found:
            # the web API exposes no model list - read the picker instead
            found = await self._dom().discover_models(holder.page)
        self._models[account_id] = (time.time(), found)
        return found

    def _dom(self):
        if self._dom_transport is None:
            from .dom import DomTransport

            self._dom_transport = DomTransport(self.browser, self.store, self.settings)
        return self._dom_transport

    # ------------------------------------------------------------------
    async def _create_conversation(self, holder: AccountPage, org: str) -> str:
        conv_id = str(uuid.uuid4())
        res = await self.browser.fetch_json(
            holder.page,
            f"/api/organizations/{org}/chat_conversations",
            method="POST",
            body={"uuid": conv_id, "name": ""},
        )
        status = res.get("status") or 0
        if status in (401, 403):
            if self.browser.is_challenge_response(res):
                raise TransportError("cloudflare challenged conversation create", kind="network")
            raise TransportError("session expired while creating conversation", kind="login",
                                 retryable=False)
        if status in (429,):
            raise TransportError("rate limited creating conversation", kind="quota")
        if status >= 400:
            raise TransportError(
                f"conversation create failed ({status}): {res.get('text', '')[:300]}", kind="http"
            )
        data = res.get("data")
        if isinstance(data, dict) and data.get("uuid"):
            return str(data["uuid"])
        return conv_id

    # ------------------------------------------------------------------
    async def send(
        self,
        account_id: str,
        prompt: str,
        *,
        model: str = "",
        conversation: dict[str, Any] | None = None,
        new_conversation: bool = False,
        timeout: float = 300.0,
    ) -> AsyncIterator[ChatEvent]:
        holder = await self._holder(account_id)
        async with holder.lock:
            holder.touch()
            try:
                await self._ensure_origin(holder)
                org = await self._org_id(holder)

                conv_id = None
                if conversation and not new_conversation:
                    conv_id = conversation.get("conversation_id")
                created = False
                if not conv_id:
                    conv_id = await self._create_conversation(holder, org)
                    created = True

                yield ChatEvent(
                    "meta",
                    data={"conversation_id": conv_id, "org": org, "new_conversation": created},
                )

                body = {
                    "prompt": prompt,
                    "timezone": "UTC",
                    "attachments": [],
                    "files": [],
                    "rendering_mode": "raw",
                    "sync_sources": [],
                    "parent_message_uuid": UUID_ZERO,
                }
                target = ModelTarget.from_any(model)
                if target.id:
                    body["model"] = target.id

                url = f"/api/organizations/{org}/chat_conversations/{conv_id}/completion"
                async for event in self._stream(holder, url, body, timeout):
                    yield event
            finally:
                holder.touch()

    async def _stream(
        self, holder: AccountPage, url: str, body: dict[str, Any], timeout: float
    ) -> AsyncIterator[ChatEvent]:
        channel = uuid.uuid4().hex
        guard = DeltaGuard()
        page = holder.page
        deadline = time.time() + timeout

        attempt = 0
        delay = POLL_IDLE
        quiet = 0
        while True:
            await page.evaluate(SEND_JS, [channel, url, body])
            retry_wait: float | None = None
            if time.time() > deadline:
                raise TransportError("stream timed out", kind="timeout")
            await asyncio.sleep(delay)
            try:
                packets = await page.evaluate("() => (window.__cbDrain ? window.__cbDrain() : [])")
            except Exception as exc:  # page navigated away mid-stream
                raise TransportError(f"page lost during stream: {exc}", kind="network")

            if packets:
                # data is flowing: poll tight, then back off while quiet
                quiet = 0
                delay = POLL_FAST
            else:
                quiet += 1
                if quiet > 3:
                    delay = min(delay * 2, POLL_MAX)
            for packet in packets or []:
                if packet.get("ch") not in (channel, None):
                    continue
                kind = packet.get("k")
                if kind == "chunk":
                    log.debug("sse: %s", str(packet.get("raw"))[:400])
                    for obj in split_sse(packet.get("raw", "")):
                        for event in event_from_object(obj):
                            if event.kind == "meta" and event.data.get("error"):
                                message = str(event.data["error"])
                                raise TransportError(message, kind=_classify_error(message))
                            if event.kind == "text":
                                for piece in guard.feed(event.text):
                                    yield ChatEvent("text", piece)
                                continue
                            yield event
                elif kind == "eof":
                    yield ChatEvent("done")
                    return
                elif kind == "http":
                    status = int(packet.get("status") or 0)
                    snippet = str(packet.get("body") or "")
                    if status == 429:
                        quota = parse_quota(snippet)
                        wait_until = (quota.resets_at if quota else 0.0) - time.time()
                        # a 5h/7d window that is over cannot be waited out inside
                        # one request; a short throttle can.
                        if attempt < 2 and (quota is None or wait_until < 120):
                            attempt += 1
                            retry_wait = 6.0 * attempt
                            if quota is None and packet.get("ra"):
                                try:
                                    retry_wait = float(packet["ra"])
                                except (TypeError, ValueError):
                                    pass
                            retry_wait = min(max(retry_wait, 2.0), 45.0)
                            log.info("rate limited, retrying in %.0fs (attempt %d)", retry_wait, attempt)
                            break
                    if status in (401, 403):
                        if self.browser.is_challenge_response(packet):
                            raise TransportError("cloudflare challenged the stream", kind="network")
                        raise TransportError(
                            f"not authorised ({status})", kind="login", status=status, retryable=False
                        )
                    if status == 429:
                        quota = parse_quota(snippet)
                        message = quota.describe() if quota else "rate limited"
                        raise TransportError(
                            message,
                            kind="quota",
                            status=status,
                            reset_at=(quota.resets_at if quota and quota.resets_at else time.time() + 90),
                            quota=quota,
                        )
                    raise TransportError(
                        f"completion http {status}: {snippet[:300]}", kind="http", status=status
                    )
                elif kind == "err":
                    raise TransportError(f"browser fetch failed: {packet.get('message')}")

            if retry_wait is not None:
                await asyncio.sleep(retry_wait)
                continue


def _classify_error(message: str) -> str:
    lowered = message.lower()
    if "limit" in lowered or "quota" in lowered:
        return "quota"
    if "login" in lowered or "auth" in lowered or "session" in lowered:
        return "login"
    if "overload" in lowered:
        return "overloaded"
    return "protocol"
