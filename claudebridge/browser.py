"""Headless Chromium management: one browser, one context per account."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from .config import CLAUDE_AI_BASE, Settings

log = logging.getLogger("claudebridge.browser")

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
// NOTE: do not fake navigator.plugins - Cloudflare's challenge script breaks
// when plugins/mimeTypes are replaced with plain arrays.
if (!window.chrome) {
    window.chrome = {runtime: {}, app: {isInstalled: false}, csi: function () {},
                     loadTimes: function () { return {}; }};
}
// headless reports SwiftShader as the WebGL renderer - report a real GPU instead
try {
    const patchGL = (proto) => {
        if (!proto) return;
        const original = proto.getParameter;
        proto.getParameter = function (p) {
            if (p === 37445) return 'Intel Inc.';
            if (p === 37446) return 'Intel Iris OpenGL Engine';
            return original.call(this, p);
        };
    };
    patchGL(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
    patchGL(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
} catch (e) {}
if (navigator.permissions && navigator.permissions.query) {
    const originalQuery = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (parameters) =>
        parameters && parameters.name === 'notifications'
            ? Promise.resolve({state: Notification.permission, onchange: null})
            : originalQuery(parameters);
}
"""

OFFSCREEN_ARGS = [
    "--window-position=-32000,-32000",
    "--window-size=1400,1000",
]

# Chrome's modern headless mode renders like a real browser (no window at all).
# Playwright's own headless=True uses the stripped "headless shell" binary, whose
# fingerprints Cloudflare flags, so we always launch the full browser and pass
# --headless=new ourselves.
NEW_HEADLESS_ARGS = ["--headless=new"]

UA_TEMPLATE = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/{version} Safari/537.36"
)


def browser_user_agent(version: str) -> str:
    """Build a UA string that agrees with the running Chromium build."""
    major = (version or "159").split(".")[0] or "159"
    return UA_TEMPLATE.format(version=f"{major}.0.0.0")

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-dev-shm-usage",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=Translate,BackForwardCache",
]

_BLOCKED_TYPES = {"image", "media", "font"}


class AccountPage:
    """A page plus the bookkeeping needed to keep one request per account."""

    __slots__ = ("account_id", "context", "page", "lock", "last_used", "state_path")

    def __init__(self, account_id: str, context, page, state_path: str = "") -> None:
        self.account_id = account_id
        self.context = context
        self.page = page
        self.lock = asyncio.Lock()
        self.last_used = time.time()
        self.state_path = state_path

    def touch(self) -> None:
        self.last_used = time.time()


class BrowserManager:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._playwright = None
        self._browser = None
        self._pages: dict[str, AccountPage] = {}
        self._create_locks: dict[str, asyncio.Lock] = {}
        self._start_lock = asyncio.Lock()
        self._state_warned: set[str] = set()
        self._ua_value: str = settings.user_agent

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        async with self._start_lock:
            if self._browser is not None:
                return
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._launch(self._playwright)
            log.debug("browser ready")

    async def _launch(self, pw):
        args = list(LAUNCH_ARGS)
        if self.settings.headless:
            args += NEW_HEADLESS_ARGS
        elif self.settings.offscreen:
            # a real window parked off-screen (used for interactive login only)
            args += OFFSCREEN_ARGS
        kwargs: dict[str, Any] = {"headless": False, "args": args}
        if self.settings.browser_channel:
            kwargs["channel"] = self.settings.browser_channel
        try:
            browser = await pw.chromium.launch(**kwargs)
        except Exception as exc:  # channel missing -> plain chromium
            log.debug("chromium channel launch failed (%s), retrying default", exc)
            kwargs.pop("channel", None)
            browser = await pw.chromium.launch(**kwargs)
        self._ua_value = browser_user_agent(browser.version)
        log.info(
            "chromium %s started (%s, ua=Chrome/%s)",
            browser.version, "headless" if self.settings.headless else "headful",
            self._ua_value.split("Chrome/")[-1].split(" ")[0],
        )
        return browser

    def _ua(self) -> str:
        if self.settings.user_agent:
            return self.settings.user_agent
        if not self._ua_value:
            self._ua_value = browser_user_agent("159")
        return self._ua_value

    async def stop(self) -> None:
        for holder in list(self._pages.values()):
            try:
                await holder.context.close()
            except Exception:
                pass
        self._pages.clear()
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
        # let the driver subprocess tear down before the loop closes (windows noise)
        try:
            await asyncio.sleep(0.25)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # contexts
    # ------------------------------------------------------------------
    def _context_options(self) -> dict[str, Any]:
        options: dict[str, Any] = {
            "viewport": {"width": self.settings.viewport_w, "height": self.settings.viewport_h},
            "locale": self.settings.locale,
            "timezone_id": "UTC",
            "device_scale_factor": 1,
            "java_script_enabled": True,
            "ignore_https_errors": False,
            "user_agent": self._ua(),
        }
        return options

    async def _load_state(self, state_path: str) -> dict[str, Any] | None:
        path = Path(state_path) if state_path else None
        if not path or not path.exists():
            return None
        try:
            data = json.loads(path.read_text("utf-8"))
        except Exception as exc:
            log.warning("could not read storage state %s: %s", path, exc)
            return None
        if not data.get("cookies"):
            return None
        return data

    async def page(self, account_id: str, state_path: str) -> AccountPage:
        lock = self._create_locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            return await self._page_locked(account_id, state_path)

    async def _page_locked(self, account_id: str, state_path: str) -> AccountPage:
        await self.start()
        holder = self._pages.get(account_id)
        if holder is not None:
            if holder.page.is_closed():
                self._pages.pop(account_id, None)
            else:
                return holder

        state = await self._load_state(state_path)
        ctx = await self._browser.new_context(**self._context_options(), storage_state=state)
        await ctx.add_init_script(STEALTH_JS)
        if self.settings.block_assets:
            await ctx.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in _BLOCKED_TYPES
                else route.continue_(),
            )
        page = await ctx.new_page()
        page.set_default_timeout(30_000)
        holder = AccountPage(account_id, ctx, page, state_path)
        self._pages[account_id] = holder
        log.info("context opened for %s", account_id)
        return holder

    async def save_state(self, account_id: str) -> bool:
        """Persist the live cookie jar (claude.ai rotates session cookies)."""
        holder = self._pages.get(account_id)
        if not holder or not holder.state_path:
            return False
        try:
            await holder.context.storage_state(path=holder.state_path)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("could not save state for %s: %s", account_id, exc)
            return False

    async def drop(self, account_id: str) -> None:
        self._create_locks.pop(account_id, None)
        holder = self._pages.pop(account_id, None)
        if not holder:
            return
        await self.save_state(account_id) if holder.state_path else None
        try:
            await holder.context.close()
        except Exception:
            pass
        log.info("context closed for %s", account_id)

    async def gc(self, ttl: float | None = None) -> int:
        ttl = self.settings.idle_account_ttl if ttl is None else ttl
        now = time.time()
        stale = [
            aid
            for aid, holder in self._pages.items()
            if now - holder.last_used > ttl and not holder.lock.locked()
        ]
        for aid in stale:
            await self.drop(aid)
        return len(stale)

    # ------------------------------------------------------------------
    # navigation helpers
    # ------------------------------------------------------------------
    async def navigate(self, page, url: str, *, attempts: int = 3, clear_timeout: float = 20.0) -> bool:
        """Navigate, retrying through Cloudflare interstitials."""
        for attempt in range(attempts):
            try:
                await page.goto(url, wait_until="domcontentloaded",
                                timeout=self.settings.page_load_timeout * 1000)
            except Exception as exc:  # noqa: BLE001
                log.debug("navigation to %s failed: %s", url, exc)
            if await self.wait_for_challenge(page, timeout=clear_timeout):
                return True
            log.info("cloudflare interstitial at %s (attempt %d/%d)", url, attempt + 1, attempts)
            await asyncio.sleep(1.0 + attempt)
            try:
                await page.reload(wait_until="domcontentloaded",
                                  timeout=self.settings.page_load_timeout * 1000)
            except Exception:
                pass
        return await self.wait_for_challenge(page, timeout=clear_timeout)

    async def open_chat(self, holder: AccountPage, fresh: bool) -> None:
        page = holder.page
        url = page.url or ""
        if fresh or "/new" not in url:
            await self.navigate(page, f"{CLAUDE_AI_BASE}/new")
        if "/login" in (page.url or "") or "/magic-link" in (page.url or ""):
            raise LoginRequired("claude.ai redirected to the login page")

    async def wait_for_challenge(self, page, timeout: float = 25.0) -> bool:
        """Wait until a Cloudflare interstitial is gone. Returns True when clear."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                state = await page.evaluate(
                    """() => {
                        const title = document.title || '';
                        const body = (document.body ? document.body.innerText : '') || '';
                        const marker = !!document.querySelector('#challenge-form, #cf-challenge-running, .cf-browser-verification');
                        const interstitial = /^Just a moment/i.test(title.trim())
                            || /Performing security verification/i.test(body.slice(0, 400))
                            || (body.trim().length < 400 && /verify you are human/i.test(body));
                        return {challenge: marker || interstitial, title};
                    }"""
                )
            except Exception:
                await asyncio.sleep(0.5)
                continue
            if not state.get("challenge"):
                return True
            await asyncio.sleep(0.5)
        return False

    async def warm_api(self, page, path: str = "/api/bootstrap", *, timeout: float = 12.0) -> bool:
        """Wait until the page can talk to the API.

        Cloudflare mints a fresh ``cf_clearance`` while the app boots; firing an
        API call before that finishes is answered with an HTML challenge.
        """
        deadline = time.time() + timeout
        delay = 0.6
        while time.time() < deadline:
            await asyncio.sleep(delay)
            delay = min(delay * 1.6, 2.5)
            try:
                result = await self._fetch_json_once_safe(page, path, "GET", None)
            except Exception:
                continue
            if int(result.get("status") or 0) not in (403, 503, 0):
                return True
        return False

    async def ensure_ready(self, page, timeout: float = 30.0) -> bool:
        """Wait until the document is not sitting on a Cloudflare interstitial."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                state = await page.evaluate(
                    "() => ({p: location.pathname || '', t: document.title || ''})"
                )
            except Exception:
                await asyncio.sleep(0.4)
                continue
            path = str(state.get("p") or "")
            title = str(state.get("t") or "").strip()
            if path.startswith("/api/challenge") or title.startswith("Just a moment"):
                await asyncio.sleep(0.8)
                continue
            return True
        return False

    async def fetch_json(self, page, path: str, *, method: str = "GET", body: Any = None,
                         retries: int = 3) -> Any:
        """Call a claude.ai JSON endpoint *from inside the page* (cookies included).

        Cloudflare occasionally answers a same-origin fetch with its interstitial;
        wait, let the clearance refresh, and try again before giving up.
        """
        await self.ensure_ready(page, timeout=15.0)
        result = await self._fetch_json_once_safe(page, path, method, body)
        for attempt in range(retries):
            if not _looks_challenged(result):
                break
            log.info("cloudflare challenged %s (attempt %d) - waiting", path, attempt + 1)
            await self.wait_for_challenge(page, timeout=8.0)
            await asyncio.sleep(1.0 + attempt)
            if attempt == retries - 1:
                # last resort: a fresh document usually re-issues cf_clearance
                try:
                    await page.reload(wait_until="domcontentloaded",
                                      timeout=self.settings.page_load_timeout * 1000)
                    await self.wait_for_challenge(page, timeout=10.0)
                except Exception:
                    pass
            result = await self._fetch_json_once_safe(page, path, method, body)
        return result

    async def _fetch_json_once_safe(self, page, path, method, body) -> Any:
        for attempt in range(2):
            try:
                return await self._fetch_json_once(page, path, method, body)
            except Exception as exc:  # noqa: BLE001
                if "Execution context was destroyed" in str(exc) and attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise
        return {"status": 0, "data": None, "text": ""}

    @staticmethod
    def is_challenge_response(result: dict[str, Any]) -> bool:
        return _looks_challenged(result)

    async def is_challenge_page(self, page) -> bool:
        try:
            result = await self._fetch_json_once_safe(page, "/api/bootstrap", "GET", None)
            return _looks_challenged(result)
        except Exception:
            return True

    async def cookie(self, context, name: str, url: str = CLAUDE_AI_BASE) -> str:
        try:
            for item in await context.cookies(url):
                if item.get("name") == name and item.get("value"):
                    return str(item["value"])
        except Exception:
            pass
        return ""

    async def _fetch_json_once(self, page, path: str, method: str, body: Any) -> Any:
        result = await page.evaluate(
            """async ({path, method, body}) => {
                const opts = {method, credentials: 'include', headers: {'accept': 'application/json'}};
                if (body !== null) { opts.headers['content-type'] = 'application/json'; opts.body = JSON.stringify(body); }
                const res = await fetch(path, opts);
                let text = '';
                try { text = await res.text(); } catch (e) { text = ''; }
                let data = null;
                try { data = JSON.parse(text); } catch (e) { data = null; }
                return {status: res.status, data, text: text.slice(0, 8000)};
            }""",
            {"path": path, "method": method, "body": body},
        )
        return result

    # ------------------------------------------------------------------
    # interactive login
    # ------------------------------------------------------------------
    async def interactive_login(self, name: str, *, timeout: float = 300.0) -> dict[str, Any]:
        """Open a visible browser, let the user log in, save storage state."""
        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        browser = None
        context = None
        try:
            browser = await pw.chromium.launch(
                headless=False,
                args=LAUNCH_ARGS + ["--start-maximized"],
            )
            self._ua_value = browser_user_agent(browser.version)
            login_options: dict[str, Any] = {
                "viewport": None,
                "locale": self.settings.locale,
                "user_agent": self._ua(),
            }
            context = await browser.new_context(**login_options)
            await context.add_init_script(STEALTH_JS)
            page = await context.new_page()
            await page.goto(f"{CLAUDE_AI_BASE}/login", wait_until="domcontentloaded")
            log.info("waiting for login of %s ...", name)

            deadline = time.time() + timeout
            state: dict[str, Any] | None = None
            while time.time() < deadline:
                await asyncio.sleep(2.0)
                cookies = await context.cookies(CLAUDE_AI_BASE)
                names = {c["name"] for c in cookies}
                if "sessionKey" in names and "https://claude.ai" in (page.url or ""):
                    url = page.url or ""
                    if "/login" not in url and "/magic-link" not in url:
                        state = await context.storage_state()
                        break
            if state is None:
                raise TimeoutError(f"no claude.ai session detected within {timeout:.0f}s")

            info = await self._probe_account(page)
            state_dir = self.settings.accounts_dir / "pending"
            state_dir.mkdir(parents=True, exist_ok=True)
            out = state_dir / f"{name or 'account'}-{int(time.time())}.json"
            out.write_text(json.dumps(state, indent=1), "utf-8")
            info["state_path"] = str(out)
            info["cookie_count"] = len(state.get("cookies", []))
            return info
        finally:
            for closable in (context, browser):
                try:
                    if closable is not None:
                        await closable.close()
                except Exception:
                    pass
            try:
                await pw.stop()
            except Exception:
                pass

    async def _probe_account(self, page) -> dict[str, Any]:
        info: dict[str, Any] = {"email": "", "plan": "", "org": ""}
        try:
            res = await self.fetch_json(page, "/api/organizations")
            data = res.get("data")
            if isinstance(data, list) and data:
                org = data[0]
                info["org"] = org.get("uuid", "")
                caps = org.get("capabilities") or []
                if isinstance(caps, list):
                    info["plan"] = ",".join(str(c) for c in caps[:4])
        except Exception:
            pass
        try:
            res = await self.fetch_json(page, "/api/account")
            if isinstance(res.get("data"), dict):
                acct = res["data"]
                info["email"] = acct.get("email_address") or acct.get("email") or ""
                info["name"] = acct.get("full_name") or ""
        except Exception:
            pass
        return info


def _looks_challenged(result: dict[str, Any]) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("status") not in (403, 503):
        return False
    text = str(result.get("text") or result.get("data") or "").lower()
    return "just a moment" in text or "security verification" in text or "<html" in text


class LoginRequired(Exception):
    """claude.ai bounced us to the login page."""
