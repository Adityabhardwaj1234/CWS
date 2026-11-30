# Cloudflare & headless notes

claude.ai is behind Cloudflare. Everything below was learned by measurement; keep it
in mind before "simplifying" the browser layer.

## What works

- **Modern headless Chrome**: launch the full browser with `--headless=new`. Playwright
  is told `headless=False` (so it uses `chrome.exe`, not the `headless_shell` binary)
  and gets the flag itself.
- **A user agent that matches the build** (`Chrome/<major>.0.0.0`, derived from
  `browser.version`). Identical flag sets fail when the UA is left to the default.
- **Stealth JS**: patch `navigator.webdriver`, `navigator.languages`, `window.chrome`,
  the WebGL renderer strings and the notification permission answer.
- **Initial scripts** (`add_init_script`) are fine.
- **Waiting**: after navigating, wait for the interstitial to clear, then warm the API
  with a cheap GET before the real call.
- **Cookie persistence**: `cf_clearance` is minted/rotated per load; save the jar on
  every drop.

## What breaks it

| Change | Result |
| --- | --- |
| `page.expose_binding(...)` | Cloudflare challenges **every** XHR (binding globals are detectable) |
| Faking `navigator.plugins` / `mimeTypes` as plain arrays | challenge never clears |
| Playwright `headless=True` (headless shell) | "Just a moment..." loop |
| UA hardcoded to a different Chrome major | challenge, client-hint mismatch |
| Firing `/api/*` immediately after `goto` | HTML 403 before clearance rotates |
| Blocking images/fonts by default | different network shape, more challenges |

## Detection handling in code

`browser.navigate()` → goto, then poll the interstitial every 0.5 s, reload with
backoff, up to 3 attempts. `browser.warm_api()` → retried GET until non-403.
`_ensure_origin` → if warming still fails, one re-navigate, then a clear
`cloudflare keeps challenging the API` error. `is_challenge_response` inspects status
plus body text (`Just a moment`, `security verification`, `<html`) so a challenge is
never mistaken for an auth error.

## If it still gets challenged

1. `python -m claudebridge doctor` — shows `warmed=`, title and status
2. `python -m claudebridge serve --headed` — a real window, off-screen
3. `python -m claudebridge accounts add --name fresh` — new clearance bound to the
   current UA
4. `CLAUDEBRIDGE_USER_AGENT="Mozilla/5.0 ... Chrome/141.0.0.0 ..."` — only if the stored
   clearance was minted for that UA

## Cookies

`cf_clearance` is bound to IP + UA. Moving the `data/` folder to another machine or
another browser build means a fresh challenge — expected, not a bug.

## Transport choice

The API transport (in-page `fetch`) is fast but must stay under the radar. If Cloudflare
tightens, `--backend dom` drives the visible UI: same navigation, but requests come from
the page itself rather than scripted `fetch` calls.
