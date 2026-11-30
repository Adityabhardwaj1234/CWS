# Troubleshooting

Work through this in order; each step is cheap.

## 1. Is the server healthy?

```bash
curl http://127.0.0.1:8787/health
```

`status: "degraded"` means no usable account. `backend: "mock"` means the server was
started with `--backend mock`.

## 2. Do the accounts work?

```bash
python -m claudebridge usage
python -m claudebridge accounts verify
```

| Reading | Meaning | Fix |
| --- | --- | --- |
| `needs_login` | cookie/session dead | `accounts remove <name>` then `accounts add` |
| `limited` + reset timer | free-plan quota spent | wait, or add accounts |
| `ok` but requests fail | browser/Cloudflare | see step 4 |

## 3. Is Claude Code wired up?

```bash
python -m claudebridge install --token <token>
claude --version && claude -p "say hi"
```

Check `~/.claude/settings.json` contains `ANTHROPIC_BASE_URL`, that no stale
`ANTHROPIC_API_KEY` overrides it, and restart the terminal.

## 4. Cloudflare

Symptoms: `cloudflare challenge did not clear`, `/api/*` returning HTML 403,
`Just a moment...`.

```bash
python -m claudebridge doctor                  # navigate + API probe with real cookies
python -m claudebridge serve --headed          # one real (off-screen) window
python -m claudebridge selftest "hi"
CLAUDEBRIDGE_LOG_LEVEL=DEBUG python -m claudebridge selftest "hi"
```

The bridge already: uses modern headless Chrome with a matching UA, avoids
`expose_binding`, reloads through interstitials, waits for `cf_clearance` rotation and
persists rotated cookies. Persistent failures usually mean a stale session — log in
again with `accounts add`.

## 5. Empty or garbled answers

```bash
python -m claudebridge selftest "Reply with exactly: ok"
python -m claudebridge serve --backend dom      # compare with the UI driver
```

If `api` fails but `dom` works, the JSON endpoints changed — run the DOM backend until
the API path catches up.

## 6. Tool calls never happen

- confirm the client sends `tools` (Claude Code restricted sets are fine)
- `CLAUDEBRIDGE_DUMP_PROMPTS=./prompts` and inspect the `<tools>` section
- check the model answer for `<tool_calls>`; a model that ignores the protocol usually
  needs a better model (`--model`), not a code change

## 7. Timeouts

`timed out waiting for claude.ai to respond` = the page or model stalled. Verify the
browser in `doctor`; if the account is throttled, requests hang until
`first_token_timeout` (90 s).

## 8. Collect a report

```bash
python -m claudebridge doctor > report.txt 2>&1
CLAUDEBRIDGE_LOG_LEVEL=DEBUG python -m claudebridge selftest "hi" >> report.txt 2>&1
```

Include the transcript, never the cookie files.

## Quick fixes table

| Symptom | Fix |
| --- | --- |
| `Playwright` / browser missing | `pip install -r requirements.txt && python -m playwright install chromium` |
| `Failed to parse URL from /api/...` | restart the server (page was off-origin) |
| `all accounts are cooling down` | wait for the reset in `usage`, or add accounts |
| port in use | `serve --port 8899` |
| `401 invalid x-api-key` | token mismatch; re-run `install --token` |
| model not available | `models --refresh`, or pick an available id |
| high memory | lower `CLAUDEBRIDGE_MAX_HISTORY_CHARS`, restart to reclaim |
| hangs at start | delete `data/models.json` cache, restart |
