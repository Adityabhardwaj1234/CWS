"""DOM transport: drive the real claude.ai UI with an adaptive locator layer.

Used automatically when the JSON endpoints change or when the page refuses
programmatic fetches. Also the source of truth for the model picker.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, AsyncIterator

from ..accounts import AccountStore
from ..browser import AccountPage, BrowserManager
from ..config import CLAUDE_AI_BASE, Settings
from ..models import ModelCatalog, normalize_models
from .base import ChatEvent, ModelInfo, ModelTarget, TransportError, detect_limit
from .sse import parse_reset

log = logging.getLogger("claudebridge.transport.dom")

DOM_HELPERS = r"""
(() => {
  if (window.__cb) return;

  // note: offsetParent is null for position:fixed subtrees, so use geometry
  const visible = (el) => {
    if (!el) return false;
    if (!el.getClientRects || el.getClientRects().length === 0) return false;
    const r = el.getBoundingClientRect();
    if (!r || (r.width < 1 && r.height < 1)) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };

  window.__cb = {
    editor() {
      const sels = [
        'div.ProseMirror[contenteditable="true"]',
        'div[contenteditable="true"][role="textbox"]',
        '[data-testid="chat-input"]',
        'div[contenteditable="true"][aria-label*="prompt" i]',
        'fieldset div[contenteditable="true"]',
        'div[contenteditable="true"]',
        'textarea',
      ];
      for (const sel of sels) {
        const els = [...document.querySelectorAll(sel)].filter(visible);
        if (els.length) return els[els.length - 1];
      }
      return null;
    },
    setText(text) {
      const el = this.editor();
      if (!el) return false;
      el.focus();
      if (el.tagName === 'TEXTAREA') {
        const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
        setter.call(el, text);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        return true;
      }
      const sel = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(el);
      sel.removeAllRanges();
      sel.addRange(range);
      document.execCommand('delete', false, null);
      document.execCommand('insertText', false, text);
      el.dispatchEvent(new InputEvent('input', {bubbles: true, data: text, inputType: 'insertText'}));
      return true;
    },
    sendButton() {
      const sels = [
        'button[aria-label="Send message"]',
        'button[aria-label*="Send" i]',
        'button[data-testid="send-button"]',
        'button[type="submit"]',
      ];
      for (const sel of sels) {
        const els = [...document.querySelectorAll(sel)].filter(visible);
        if (els.length) return els[els.length - 1];
      }
      return null;
    },
    stopButton() {
      const sels = [
        'button[aria-label*="Stop" i]',
        'button[data-testid="stop-button"]',
        'button[aria-label*="stop response" i]',
      ];
      for (const sel of sels) {
        const els = [...document.querySelectorAll(sel)].filter(visible);
        if (els.length) return els[els.length - 1];
      }
      return null;
    },
    transcriptRoot() {
      return document.querySelector('[data-testid="transcript-list"]')
          || document.querySelector('[data-testid="chat-column-body"]')
          || document.body;
    },
    assistantNodes() {
      const root = this.transcriptRoot();
      const sels = [
        '[data-testid="assistant-message"] .prose',
        '[data-testid="assistant-message"] [class*="prose"]',
        '[data-testid="assistant-message"]',
        'div.font-claude-message',
        '[data-testid="chat-message"]',
        '[data-is-streaming]',
      ];
      for (const sel of sels) {
        const els = [...root.querySelectorAll(sel)].filter(visible);
        if (els.length) return els;
      }
      // last resort: markdown blocks *inside the transcript* (never the sidebar)
      return [...root.querySelectorAll('[class*="prose"], [class*="markdown"]')].filter(visible);
    },
    lastAssistantRaw() {
      const nodes = this.assistantNodes();
      if (!nodes.length) return '';
      return (nodes[nodes.length - 1].innerText || '');
    },
    lastAssistantText() {
      const nodes = this.assistantNodes();
      if (!nodes.length) return '';
      const last = nodes[nodes.length - 1];
      const text = (last.innerText || last.textContent || '');
      return text.replace(/\u00a0/g, ' ');
    },
    assistantCount() { return this.assistantNodes().length; },
    streaming() {
      if (this.stopButton()) return true;
      const nodes = [...document.querySelectorAll('[data-is-streaming="true"]')].filter(visible);
      if (nodes.length) return true;
      if (document.querySelector('[data-testid="streaming-indicator"]')) return true;
      return false;
    },
    modelButton() {
      const sels = [
        'button[data-testid="model-selector-dropdown"]',
        'button[data-testid="model-selector"]',
        'button[aria-label*="model" i]',
      ];
      for (const sel of sels) {
        const els = [...document.querySelectorAll(sel)].filter(visible);
        if (els.length) return els[els.length - 1];
      }
      const buttons = [...document.querySelectorAll('button')].filter(visible);
      return buttons.find(b => /^(claude\s+)?(opus|sonnet|haiku)|select model|change model/i.test((b.innerText||'').trim())) || null;
    },
    modelOptions() {
      const sels = [
        '[role="menu"] [role="menuitem"]',
        '[role="menu"] [role="menuitemradio"]',
        '[role="listbox"] [role="option"]',
        '[role="dialog"] button',
        '[role="menu"] button',
      ];
      for (const sel of sels) {
        const els = [...document.querySelectorAll(sel)].filter(visible);
        if (els.length) return els;
      }
      return [];
    },
    dismissConsent() {
      const wanted = ['consent-accept', 'consent-reject'];
      for (const id of wanted) {
        const el = document.querySelector('[data-testid="' + id + '"]');
        if (visible(el)) { el.click(); return id; }
      }
      const buttons = [...document.querySelectorAll('button')].filter(visible);
      const byText = buttons.find(b => /^(accept all|reject all)$/i.test((b.innerText || '').trim()));
      if (byText) { byText.click(); return 'text'; }
      return '';
    },
    bodyText() { return document.body ? (document.body.innerText || '') : ''; },
    onLoginPage() {
      const path = location.pathname || '';
      if (path.startsWith('/login') || path.startsWith('/magic-link')) return true;
      if (location.hostname && !/claude\.ai$/.test(location.hostname)) return false;
      return !!document.querySelector('input[name="email"], input[type="email"]');
    },
  };
})();
"""


class DomTransport:
    name = "dom"

    def __init__(
        self,
        browser: BrowserManager,
        store: AccountStore,
        settings: Settings,
        catalog: ModelCatalog | None = None,
    ) -> None:
        self.browser = browser
        self.store = store
        self.settings = settings
        self.catalog = catalog
        self._ready: set[int] = set()
        self._conv_url: dict[str, str] = {}
        self._model_cache: dict[str, tuple[float, list[ModelInfo]]] = {}

    async def aclose(self) -> None:
        self._conv_url.clear()
        self._model_cache.clear()

    # ------------------------------------------------------------------
    async def _holder(self, account_id: str) -> AccountPage:
        acct = self.store.get(account_id)
        if acct is None or not acct.state_path:
            raise TransportError("account has no saved login", kind="login", retryable=False)
        holder = await self.browser.page(account_id, acct.state_path)
        if id(holder.page) not in self._ready:
            await holder.page.add_init_script(DOM_HELPERS)
            try:
                await holder.page.evaluate(DOM_HELPERS)
            except Exception:
                pass
            self._ready.add(id(holder.page))
        return holder

    async def _eval(self, page, js, arg=None):
        """page.evaluate that survives Cloudflare/SPA navigations."""
        last: Exception | None = None
        for _ in range(4):
            try:
                return await page.evaluate(js, arg)
            except Exception as exc:  # noqa: BLE001
                last = exc
                text = str(exc)
                if "Execution context was destroyed" not in text and "navigat" not in text.lower():
                    raise
                await asyncio.sleep(0.4)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                try:
                    await self._eval(page, DOM_HELPERS)
                except Exception:
                    pass
        if last is not None:
            raise last

    async def _ensure_page(self, holder: AccountPage, fresh: bool) -> None:
        page = holder.page
        url = page.url or ""
        target = None
        if fresh or not url.startswith(CLAUDE_AI_BASE):
            target = f"{CLAUDE_AI_BASE}/new"
        else:
            stored = self._conv_url.get(holder.account_id)
            if stored and stored not in url and "/new" not in url:
                target = stored
        if target:
            await self.browser.navigate(page, target)

        if await self._eval(page, "window.__cb ? window.__cb.onLoginPage() : false"):
            raise TransportError("claude.ai session expired (login page)", kind="login",
                                 retryable=False)

        if not await self.browser.wait_for_challenge(page, timeout=8.0):
            log.info("challenge on %s - reloading once", holder.account_id)
            if not await self.browser.navigate(
                page, f"{CLAUDE_AI_BASE}/new" if "/new" not in (page.url or "") else page.url,
                attempts=2,
            ):
                raise TransportError(
                    f"cloudflare challenge did not clear (url={page.url})", kind="network"
                )

        try:
            await self._eval(page, "window.__cb && window.__cb.dismissConsent()")
        except Exception:
            pass

        # wait for the composer to be usable
        deadline = time.time() + 30
        while time.time() < deadline:
            if await self._eval(page, "!!(window.__cb && window.__cb.editor())"):
                return
            await asyncio.sleep(0.25)
        raise TransportError("composer not found on claude.ai", kind="protocol")

    # ------------------------------------------------------------------
    async def models(self, account_id: str) -> list[ModelInfo]:
        cached = self._model_cache.get(account_id)
        if cached and time.time() - cached[0] < self.settings.models_cache_ttl:
            return cached[1]
        holder = await self._holder(account_id)
        async with holder.lock:
            await self._ensure_page(holder, fresh=not (holder.page.url or "").startswith(CLAUDE_AI_BASE))
            found = await self.discover_models(holder.page)
        self._model_cache[account_id] = (time.time(), found)
        return found

    async def _open_model_menu(self, page) -> bool:
        # clear any half-open popup so the click actually opens the picker
        for _ in range(2):
            try:
                await page.keyboard.press("Escape")
            except Exception:
                break
            await asyncio.sleep(0.1)
        for attempt in range(3):
            clicked = await self._eval(page, 
                "(window.__cb && window.__cb.modelButton())"
                " ? (window.__cb.modelButton().click(), true) : false"
            )
            if not clicked:
                await asyncio.sleep(0.4)
                continue
            for _ in range(10):
                await asyncio.sleep(0.15)
                opened = await self._eval(page, 
                    """() => [...document.querySelectorAll('[role="menuitem"],[role="menuitemradio"]')]
                        .some(e => e.getClientRects().length > 0)"""
                )
                if opened:
                    return True
            if attempt < 2:
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                await asyncio.sleep(0.4)
                await self._eval(page, "(window.__cb && window.__cb.modelButton())"
                                    " ? (window.__cb.modelButton().click(), true) : false")
        log.warning("model picker did not open")
        return False

    async def _read_model_menu(self, page) -> dict[str, ModelInfo]:
        items = await self._eval(page, 
            """() => [...document.querySelectorAll('[role="menuitem"],[role="menuitemradio"],[role="option"]')]
                .filter(e => e.getClientRects().length > 0)
                .map(e => ({
                    id: e.getAttribute('data-model-id') || '',
                    text: (e.innerText || '').trim(),
                    checked: e.getAttribute('aria-checked') === 'true',
                }))
                .filter(x => x.id || /^(opus|sonnet|haiku|fable)[ ]*[0-9]/i.test(x.text))"""
        )
        found: dict[str, ModelInfo] = {}
        for item in items or []:
            model_id = (item.get("id") or "").strip()
            text = (item.get("text") or "").strip()
            if not text:
                continue
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            label = lines[0] if lines else text
            if not model_id:
                model_id = "claude-" + re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
            locked = "upgrade" in text.lower()
            found[model_id] = ModelInfo(
                id=model_id,
                display_name=label,
                family=_family(label),
                description=" | ".join(lines[1:])[:200],
                selector=label,
                available=not locked,
                source="dom",
            )
        return found

    async def discover_models(self, page) -> list[ModelInfo]:
        # needs the DOM helpers even when the page belongs to another transport
        if not await self._eval(page, "() => !!window.__cb"):
            await self._eval(page, DOM_HELPERS)
        found: dict[str, ModelInfo] = {}
        try:
            if not await self._open_model_menu(page):
                return []
            found.update(await self._read_model_menu(page))
            more = await self._eval(page, 
                """() => {
                    const el = [...document.querySelectorAll('[role="menuitem"],[role="button"],button')]
                        .find(e => e.getClientRects().length > 0 && /more models/i.test(e.innerText || ''));
                    if (el) { el.click(); return true; }
                    return false;
                }"""
            )
            if more:
                await asyncio.sleep(0.8)
                found.update(await self._read_model_menu(page))
        except Exception as exc:  # noqa: BLE001
            log.debug("model discovery failed: %s", exc)
        finally:
            # the "More models" submenu needs a second Escape to fully close
            for _ in range(2):
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    break
                await asyncio.sleep(0.2)
        return list(found.values())

    async def _click_model(self, page, model_id: str, label: str) -> str:
        return await self._eval(page, 
            """([wantId, wantLabel]) => {
                const items = [...document.querySelectorAll('[role="menuitem"],[role="menuitemradio"],[role="option"]')]
                    .filter(e => e.getClientRects().length > 0);
                if (wantId) {
                    const exact = items.find(e => e.getAttribute('data-model-id') === wantId);
                    if (exact) { exact.click(); return wantId; }
                }
                const label = (wantLabel || '').toLowerCase().replace(/[ 	]+/g, ' ').trim();
                if (label) {
                    const byText = items.find(e => {
                        const first = ((e.innerText || '').trim().split('
')[0] || '').toLowerCase().trim();
                        return first === label;
                    }) || items.find(e => (e.innerText || '').toLowerCase().includes(label));
                    if (byText) { byText.click(); return byText.getAttribute('data-model-id') || 'label'; }
                }
                return '';
            }""",
            [model_id, label],
        )

    async def _select_model(self, page, target) -> bool:
        """Pick a model in the web UI, expanding "More models" when needed."""
        if target is None:
            return False
        model_id = getattr(target, "id", "") or ""
        label = getattr(target, "display_name", "") or getattr(target, "label", "") or ""
        try:
            if not await self._open_model_menu(page):
                return False
            picked = await self._click_model(page, model_id, label)
            if not picked:
                more = await self._eval(page, 
                    """() => {
                        const el = [...document.querySelectorAll('[role="menuitem"],[role="button"],button')]
                            .find(e => e.getClientRects().length > 0 && /more models/i.test(e.innerText || ''));
                        if (el) { el.click(); return true; }
                        return false;
                    }"""
                )
                if more:
                    await asyncio.sleep(0.8)
                    picked = await self._click_model(page, model_id, label)
            await asyncio.sleep(0.25)
            for _ in range(2):
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    break
                await asyncio.sleep(0.15)
            if picked:
                log.info("model selected: %s (%s)", picked, label or model_id)
            return bool(picked)
        except Exception as exc:  # noqa: BLE001
            log.debug("model select failed: %s", exc)
            return False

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
                await self._ensure_page(holder, fresh=new_conversation)
                page = holder.page

                target = ModelTarget.from_any(model)
                if target.label:
                    await self._select_model(page, target)

                baseline = int(await self._eval(page, "window.__cb.assistantCount()") or 0)

                ok = await self._eval(page, "(t) => window.__cb.setText(t)", prompt)
                if not ok:
                    raise TransportError("could not focus the composer", kind="protocol")
                await asyncio.sleep(0.15)

                submitted = await self._submit(page)
                if not submitted:
                    raise TransportError("could not submit the prompt", kind="protocol")

                yield ChatEvent("meta", data={"conversation_id": "", "new_conversation": new_conversation,
                                              "url": page.url})

                started = False
                started_deadline = time.time() + self.settings.first_token_timeout
                last_text = ""
                last_change = time.time()
                hard_deadline = time.time() + timeout
                emitted_any = False

                while time.time() < hard_deadline:
                    await asyncio.sleep(0.12)
                    count = int(await self._eval(page, "window.__cb.assistantCount()") or 0)
                    text = str(await self._eval(page, "window.__cb.lastAssistantText()") or "")
                    streaming = bool(await self._eval(page, "window.__cb.streaming()"))

                    if not started:
                        if count > baseline or text or streaming:
                            started = True
                        elif time.time() > started_deadline:
                            if await self._hit_limit(page):
                                yield ChatEvent("limit", data={"reset_at": await self._limit_reset(page)})
                                return
                            raise TransportError("no response started", kind="timeout")

                    if text != last_text:
                        delta = _diff(last_text, text)
                        last_text = text
                        last_change = time.time()
                        if delta:
                            emitted_any = True
                            yield ChatEvent("text", delta)
                        continue

                    if started and not streaming and text and time.time() - last_change > 0.9:
                        break

                # final flush + completion checks
                final_text = str(await self._eval(page, "window.__cb.lastAssistantText()") or "")
                delta = _diff(last_text, final_text)
                if delta:
                    yield ChatEvent("text", delta)

                if not emitted_any and not final_text:
                    if await self._hit_limit(page):
                        yield ChatEvent("limit", data={"reset_at": await self._limit_reset(page)})
                        return
                    raise TransportError("empty response from claude.ai", kind="protocol")

                if await self._hit_limit(page):
                    reset_at = await self._limit_reset(page)
                    if reset_at:
                        yield ChatEvent("limit", data={"reset_at": reset_at})

                self._conv_url[account_id] = page.url
                yield ChatEvent("done", data={"url": page.url})
            finally:
                holder.touch()

    async def _submit(self, page) -> bool:
        clicked = await self._eval(page, 
            "(window.__cb && window.__cb.sendButton()) ? (window.__cb.sendButton().click(), true) : false"
        )
        if clicked:
            return True
        try:
            await page.keyboard.press("Enter")
            return True
        except Exception:
            return False

    async def _hit_limit(self, page) -> bool:
        try:
            text = str(await self._eval(page, "window.__cb.bodyText()") or "")
        except Exception:
            return False
        hit, _ = detect_limit(text)
        return hit

    async def _limit_reset(self, page) -> float | None:
        try:
            text = str(await self._eval(page, "window.__cb.bodyText()") or "")
        except Exception:
            return None
        _, reset_at = detect_limit(text)
        if reset_at:
            return reset_at
        match = re.search(r"resets?\s+(?:at\s+)?([0-9]{1,2}[:.][0-9]{2}\s*(?:am|pm)?)", text, re.I)
        return parse_reset(match.group(1)) if match else None


def _family(text: str) -> str:
    lowered = (text or "").lower()
    for family in ("opus", "sonnet", "haiku"):
        if family in lowered:
            return family
    return ""


def _diff(old: str, new: str) -> str:
    """Best-effort append-only diff for a re-rendering markdown DOM."""
    if not new:
        return ""
    if new == old:
        return ""
    if new.startswith(old):
        return new[len(old):]
    # markdown re-render changed earlier text: emit from the common prefix
    limit = min(len(old), len(new))
    i = 0
    while i < limit and old[i] == new[i]:
        i += 1
    if i >= int(len(old) * 0.7) and len(new) > i:
        return new[i:]
    if len(new) > len(old) + 8 and i < int(len(old) * 0.7):
        # heavy rewrite - surface the new tail rather than lose content
        return "\n" + new[i:]
    return ""
