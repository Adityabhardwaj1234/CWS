import asyncio, os, time
import pytest

pytestmark = pytest.mark.slow

async def _trial(headless: bool, label: str):
    from claudebridge.config import Settings
    from claudebridge.browser import BrowserManager

    s = Settings(headless=headless, data_dir=None) if False else Settings(headless=headless)
    s.data_dir = __import__("pathlib").Path("tests/.probe")
    s.ensure_dirs()
    b = BrowserManager(s)
    await b.start()
    try:
        h = await b.page(f"probe-{label}", "data/accounts/acct_83796ab93c/state.json")
        page = h.page
        await b.navigate(page, "https://claude.ai/new")
        t0 = time.time()
        states = []
        for _ in range(20):
            await asyncio.sleep(2)
            st = await page.evaluate("() => ({p: location.pathname, t: document.title})")
            states.append((round(time.time()-t0), st["p"][:34], st["t"][:22]))
            if st["p"].startswith("/chat") or "challenge" not in st["p"]:
                if "challenge_redirect" not in st["p"]:
                    break
        print(f"\n[{label}] {states}", flush=True)
        r = await b.fetch_json(page, "/api/bootstrap", retries=1)
        print(f"[{label}] bootstrap after settle: {r['status']}", flush=True)
        await b.drop(f"probe-{label}")
        return r["status"] == 200
    finally:
        await b.stop()


async def test_headless_challenge_resolution():
    ok = await _trial(True, "headless")
    print("headless ok:", ok, flush=True)


async def test_headful_challenge_resolution():
    ok = await _trial(False, "headful")
    print("headful ok:", ok, flush=True)
