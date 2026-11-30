"""Live claude.ai checks (headless Chromium). Skipped unless CLAUDEBRIDGE_LIVE=1.

These are the tests that touch the real site. They are tolerant: a missing
login is reported, not failed, so they double as a readiness probe.
"""

from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.slow

LIVE = os.environ.get("CLAUDEBRIDGE_LIVE") == "1"

requires_live = pytest.mark.skipif(not LIVE, reason="set CLAUDEBRIDGE_LIVE=1 to run")


@pytest.fixture
async def browser(settings):
    from claudebridge.browser import BrowserManager

    settings.headless = True
    manager = BrowserManager(settings)
    await manager.start()
    yield manager
    await manager.stop()


@requires_live
async def test_chromium_loads_the_site(browser):
    page = await browser._browser.new_page()
    response = await page.goto(
        "https://claude.ai/new", wait_until="domcontentloaded", timeout=60000
    )
    assert response is not None
    assert response.status < 500
    assert page.url.startswith("https://claude.ai")
    title = await page.title()
    assert title
    await page.close()


@requires_live
async def test_json_endpoints_are_reachable(browser, settings):
    holder = await browser.page("probe-api", str(settings.data_dir / "missing.json"))
    page = holder.page
    await page.goto("https://claude.ai/new", wait_until="domcontentloaded", timeout=60000)
    await browser.wait_for_challenge(page)
    result = await browser.fetch_json(page, "/api/organizations")
    print("organizations ->", result.get("status"), str(result.get("text"))[:300])
    assert result.get("status") in (200, 401, 403)
    await browser.drop("probe-api")


@requires_live
async def test_composer_or_login_page_is_discoverable(browser, settings):
    import asyncio
    import time

    from claudebridge.transport.dom import DOM_HELPERS

    holder = await browser.page("probe", str(settings.data_dir / "missing.json"))
    page = holder.page
    await page.goto("https://claude.ai/new", wait_until="domcontentloaded", timeout=60000)
    await page.evaluate(DOM_HELPERS)

    on_login = False
    has_editor = False
    deadline = time.time() + 25
    while time.time() < deadline:
        if await page.evaluate("window.__cb.onLoginPage()"):
            on_login = True
            break
        if await page.evaluate("!!window.__cb.editor()"):
            has_editor = True
            break
        await asyncio.sleep(0.5)
    print(f"on_login_page={on_login} composer_found={has_editor} url={page.url}")
    assert on_login or has_editor, "neither the composer nor the login page was detected"
    await browser.drop("probe")
