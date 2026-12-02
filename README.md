# claudebridge

Use **claude.ai web accounts** (free plan included) as an **Anthropic Messages API**
backend, so **Claude Code** — and any other Anthropic-SDK client — can run off them.

No API key, no paid plan, no external services. One Python process, a real headless
Chromium, and a local HTTP server that speaks the exact wire format Claude Code expects.

```
Claude Code ──HTTP/SSE──▶ claudebridge ──CDP──▶ Chromium (headless) ──▶ claude.ai
                                   │
                                   └─ account rotation, quota tracking, model discovery
```

---

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Adding accounts](#adding-accounts)
- [Connecting Claude Code](#connecting-claude-code)
- [CLI reference](#cli-reference)
- [HTTP API](#http-api)
- [Tool support](#tool-support)
- [MCP servers](#mcp-servers)
- [Models](#models)
- [Accounts, rotation and quota](#accounts-rotation-and-quota)
- [Headless mode and Cloudflare](#headless-mode-and-cloudflare)
- [Configuration](#configuration)
- [Admin dashboard](#admin-dashboard)
- [Architecture](#architecture)
- [Troubleshooting](#troubleshooting)
- [Testing](#testing)
- [Verification status](docs/VERIFY.md)
- [Security notes](#security-notes)
- [FAQ](#faq)
- **[Full documentation](docs/README.md)** — usage recipes, API reference, Claude Code
  compatibility, tool protocol, quota model, Cloudflare notes, troubleshooting

---

## Features

**Everything Claude Code sends is handled**, not just plain chat:

| Claude Code feature | Support |
| --- | --- |
| Streaming responses (SSE) | ✅ `message_start` → `content_block_delta` → `message_stop`, `ping` keep-alives |
| Built-in tools (`Read`, `Write`, `Edit`, `Bash`, `Grep`, `Glob`, `Agent`, `Skill`, …) | ✅ every schema passed through verbatim |
| Parallel tool calls (several `tool_use` blocks in one turn) | ✅ |
| Deferred tools + `ToolSearch` (`WebFetch`, `WebSearch`, `NotebookEdit`, MCP, cron, worktrees) | ✅ discovery results pass through both ways |
| MCP tools (`mcp__server__tool`) | ✅ |
| Multi-turn tool loops (`tool_result` → next request) | ✅ |
| Conversation reuse / `--continue` / `--resume` | ✅ delta prompts, per-session conversation ids |
| `tool_choice` (`auto` / `any` / `tool` / `none`) | ✅ translated into prompt constraints |
| `stop_sequences` | ✅ stream is cut, `stop_reason: "stop_sequence"` |
| `max_tokens` | ✅ `stop_reason: "max_tokens"` |
| `thinking` requests, `cache_control`, `metadata`, `top_p`, `top_k`, `temperature` | ✅ accepted and honoured where the web UI allows |
| `count_tokens` | ✅ |
| `/v1/models`, `/v1/models/{id}` | ✅ live list scraped from the web model picker |
| Images / documents in messages | ✅ described inline in the prompt |
| Subagents (`Agent`), slash commands, hooks, output styles | ✅ (client-side; the bridge carries the traffic) |
| Multiple accounts + automatic rotation | ✅ |
| Free-plan quota tracking | ✅ parsed from the API, exposed, counted down |
| Model picker discovery + alias resolution (`claude-sonnet-4-5-20250929` → live model) | ✅ |
| Admin dashboard (`/admin`) | ✅ |

Transport is double-buffered: a fast in-page `fetch()` JSON transport, plus a DOM
fallback that drives the real UI, with an automatic breaker between them.

## Requirements

- Windows 10/11, macOS or Linux
- Python 3.10+
- Claude Code (`npm i -g @anthropic-ai/claude-code`) — only for the client side
- A claude.ai account (free plan is fine; more accounts = more quota)
- ~600 MB disk for the bundled Chromium

## Install

```bash
git clone https://github.com/Adityabhardwaj1234/CWS
cd CWS
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux
pip install -r requirements.txt
python -m playwright install chromium
```

Then start the bridge:

```bash
python -m claudebridge serve            # http://127.0.0.1:8787
```

## Quick start (Windows, one click)

Double-click **`setup.bat`**. It installs what is missing, creates the token, starts the
bridge, lets you pick a working folder in Explorer, lists the account's live models to
choose from, and opens Claude Code on that folder with the chosen model. It warns first
if the free window is spent, and it is safe to run again.

```
python -m claudebridge accounts add --name main   # log in once, in a real window
python -m claudebridge serve --token secret       # start the API (writes data/token.txt)
python -m claudebridge install                    # point Claude Code at it (uses that token)
claude -p "create hello.txt with the text hi"     # done
```

`install` reuses `data/token.txt`, so `--token` is only needed when the token lives
elsewhere. Needs quota left — check `python -m claudebridge usage` first.

Day-to-day recipes (services, backups, client SDKs): [docs/USAGE.md](docs/USAGE.md).
Claude Code specifics and limits: [docs/CLAUDE-CODE.md](docs/CLAUDE-CODE.md).

`install` writes `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_MODEL`
and `ANTHROPIC_SMALL_FAST_MODEL` into `~/.claude/settings.json` (honours
`CLAUDE_CONFIG_DIR`). `python -m claudebridge install --remove` undoes it.

Prefer environment variables? Set them yourself:

```powershell
$env:ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
$env:ANTHROPIC_AUTH_TOKEN="secret"
$env:ANTHROPIC_MODEL="claude-sonnet-4-5-20250929"
$env:ANTHROPIC_SMALL_FAST_MODEL="claude-haiku-4-5-20251001"
claude
```

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8787
export ANTHROPIC_AUTH_TOKEN=secret
export ANTHROPIC_MODEL=claude-sonnet-4-5-20250929
claude
```

`ANTHROPIC_MODEL` may be any Anthropic model id or alias — it is resolved to a model
the logged-in account can actually use (see [Models](#models)).

`setup.bat` writes nothing outside `data/` and `~/.claude/settings.json` (backed up if
invalid) and can be re-run any time. The manual steps below are for macOS/Linux or for
fine control.

## Adding accounts

```bash
python -m claudebridge accounts add --name work        # visible browser, log in, done
python -m claudebridge accounts add                    # auto-named
python -m claudebridge accounts import cookies.json    # Playwright storage state / cookie JSON
python -m claudebridge accounts import cookies.txt     # Netscape cookie file
python -m claudebridge accounts list                   # status, requests, quota
python -m claudebridge accounts verify                 # re-check every account
python -m claudebridge accounts remove work
```

The login window closes itself as soon as a claude.ai session cookie appears.
Cookies are stored per account under `data/accounts/<id>/state.json` (mode-restricted).
Accounts are also addable from the [admin dashboard](#admin-dashboard) and with
`add-account.bat`.

Only one login is needed — the session is refreshed automatically afterwards.

## Connecting Claude Code

| Setting | Value |
| --- | --- |
| `ANTHROPIC_BASE_URL` | `http://127.0.0.1:8787` |
| `ANTHROPIC_AUTH_TOKEN` | the `--token` you started the server with |
| `ANTHROPIC_MODEL` | any model id/alias, e.g. `claude-sonnet-4-5-20250929` |
| `ANTHROPIC_SMALL_FAST_MODEL` | `claude-haiku-4-5-20251001` |

Useful flags:

```bash
claude -p "explain this repo" --allowedTools "Read,Grep,Glob"
claude --continue                       # reuse the previous conversation
claude --resume <session-id>            # resume a specific session
claude -p "refactor x" --output-format stream-json
```

## CLI reference

| Command | Purpose |
| --- | --- |
| `serve` | run the API server (`--port`, `--host`, `--token`, `--backend`, `--headless/--headed`) |
| `accounts add\|import\|list\|verify\|remove` | manage claude.ai sessions |
| `models` | show the discovered model catalog (`--refresh`) |
| `usage` | per-account quota windows and reset countdowns |
| `doctor` | environment, browser and account diagnostics |
| `selftest "<prompt>"` | send one prompt through the whole pipeline |
| `install [--token] [--remove]` | write/remove the Claude Code env block |
| `protocol` | print the rendered tool-protocol prompt |

Exit codes: `0` ok, `1` problem (used by `doctor`, `selftest`, `verify`).

## HTTP API

Full request/response/error reference: [docs/API.md](docs/API.md).

Anthropic-compatible. Auth via `x-api-key` or `Authorization: Bearer`, both equal
to `--token` (omit `--token` to disable auth).

| Method | Path | Notes |
| --- | --- | --- |
| `POST` | `/v1/messages` | Messages API, `stream: true\|false` |
| `POST` | `/v1/messages/count_tokens` | input-token estimate |
| `GET` | `/v1/models` | live models |
| `GET` | `/v1/models/{id}` | resolve one model |
| `GET` | `/usage` | quota per account |
| `GET` | `/health` | status, backend, account + model counts |
| `GET`/`HEAD` | `/api/hello` | connectivity probe |
| `GET` | `/admin` | dashboard |

```bash
curl -N http://127.0.0.1:8787/v1/messages \
  -H "x-api-key: secret" -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-5-20250929","max_tokens":256,"stream":true,
       "messages":[{"role":"user","content":"hi"}]}'
```

Error bodies are Anthropic-shaped. Status codes: `400` bad request, `401` auth,
`429 rate_limit_error` when quota is exhausted (with `retry-after`), `529
overloaded_error` when every account is cooling down, `500` otherwise.

## Tool support

Design and guarantees: [docs/TOOL-PROTOCOL.md](docs/TOOL-PROTOCOL.md).

The web UI has no native function calling, so the bridge teaches the model a
text protocol: it finishes a turn with

```
<tool_calls>
[{"name": "Read", "input": {"file_path": "a.txt"}}]
</tool_calls>
```

A streaming parser converts that into real `tool_use` blocks, so Claude Code's agent
loop is untouched. The parser tolerates fenced blocks, `<invoke>` XML, bare JSON,
several calls per turn and truncated/malformed JSON (it repairs them).

Tools are rendered once per request from the exact schemas the client sent — built-in
Claude Code tools, deferred tools and `mcp__*` tools alike — so nothing is hard-coded.

## MCP servers

Nothing to configure: MCP tools arrive as ordinary tools.

```bash
claude mcp add my-server -- python path/to/server.py     # stdio
claude mcp add --transport http docs https://mcp.example.com   # http/sse
claude -p "call the my-server tool"
```

Claude Code advertises MCP tools as deferred, calls `ToolSearch`, gets the schema in a
`<functions>` block and then invokes `mcp__my-server__tool`; all of that flows through
the bridge.

## Models

Models are scraped from the account's own picker (the web API exposes no model list),
refreshed on start, cacheable and merged across accounts. Locked models are kept but
ranked lower; model selection prefers an available one.

Requested ids resolve in this order: exact id → display name → family alias
(`sonnet`, `opus`, `haiku`, `fable`) → newest available model of that family.

## Accounts, rotation and quota

Details and budgeting: [docs/QUOTA.md](docs/QUOTA.md).

- **Rotation**: requests spread across usable accounts, avoiding ones already busy; a
  failing account is skipped and cooled down.
- **Quota**: the API's 429 payload (`5h` / `7d` windows, `resetsAt`) is parsed. The
  account is parked until the exact reset time, and usage shows up in `/usage`, the
  CLI (`usage`, `list`, `doctor`) and the dashboard.
- **Login expiry**: an expired session is flagged, re-checked every 3 minutes and
  self-heals once you log in again.
- Free plan ceilings are roughly 30 messages / 5 h and a small weekly cap — add
  accounts to scale.

```
account-5666       limited     5-hour limit reached - resets in 3h18m
  5-hour   101.0% used
  7-day      4.0% used
```

## Headless mode and Cloudflare

Measurement notes: [docs/CLOUDFLARE.md](docs/CLOUDFLARE.md).

claude.ai sits behind Cloudflare. The bridge runs **modern headless Chrome**
(`--headless=new`): no window, real rendering, real fingerprints.

What it does to stay trusted:

- launches full Chromium with `--headless=new` (not the stripped `headless_shell`)
- sends a user agent that matches the running build exactly
- patches only harmless automation tells (`navigator.webdriver`, `languages`,
  `window.chrome`, WebGL renderer, notification permission)
- **never uses `page.expose_binding`** — that leaks a detectable global and makes
  Cloudflare challenge every XHR; the transport polls a JS buffer instead
- detects the interstitial, reloads with backoff, waits for `cf_clearance` rotation
  before touching the API, and re-runs the challenge once before failing
- persists rotated cookies immediately

If Cloudflare still fights back:

```bash
python -m claudebridge serve --headed     # one real window, off-screen
python -m claudebridge doctor             # reachability + API probe
CLAUDEBRIDGE_HEADLESS=0 python -m claudebridge selftest "hi"
```

## Configuration

Environment variables (all optional):

| Variable | Default | Meaning |
| --- | --- | --- |
| `CLAUDEBRIDGE_PORT` / `_HOST` | `8787` / `127.0.0.1` | bind address |
| `CLAUDEBRIDGE_TOKEN` | – | required API token |
| `CLAUDEBRIDGE_BACKEND` | `auto` | `auto`, `api`, `dom`, `mock` |
| `CLAUDEBRIDGE_HEADLESS` | `1` | `0` = visible/off-screen window |
| `CLAUDEBRIDGE_OFFSCREEN` | `1` | keep a headful window off-screen |
| `CLAUDEBRIDGE_USER_AGENT` | auto | override the UA |
| `CLAUDEBRIDGE_BROWSER_CHANNEL` | – | `chrome`, `msedge`, … |
| `CLAUDEBRIDGE_DATA_DIR` | `./data` | state, caches, accounts |
| `CLAUDEBRIDGE_QUOTA_COOLDOWN` | `18000` | fallback cooldown (s) |
| `CLAUDEBRIDGE_WAIT_QUOTA` | `240` | wait out a quota reset closer than this instead of 429 |
| `CLAUDEBRIDGE_SESSION_MODE` | `reuse` | `stateless` disables reuse |
| `CLAUDEBRIDGE_MAX_HISTORY_CHARS` | `180000` | prompt history budget |
| `CLAUDEBRIDGE_LOG_LEVEL` | `INFO` | `DEBUG` for wire dumps |

## Admin dashboard

`http://127.0.0.1:8787/admin` — account status/usage, live quota bars, model catalog,
request stats, login and verify buttons, recent turns.

## Architecture

Module map and invariants: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```
claudebridge/
  server.py      FastAPI surface (Anthropic API, admin, /usage)
  engine.py      account choice, rotation, reuse, timeouts, stop/max_tokens
  transcript.py  prompt rendering (system, history, tools, tool results)
  toolproto.py   tool protocol text + streaming parser
  wire.py        SSE frames / message accumulation
  quota.py       429 payload parsing
  models.py      catalog, discovery, resolution, cache
  accounts.py    account store, cooldowns, quota snapshots
  browser.py     Chromium lifecycle, stealth, navigation, challenge handling
  transport/     api (in-page fetch, polling), dom (UI), mock, breaker
```

One request path: server → engine (pick account, dedupe history, render prompt) →
transport → SSE events → Anthropic frames. `wire.py` serves the streaming and
non-streaming paths from one accumulator so they cannot drift.

## Troubleshooting

Ordered diagnosis: [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md).

| Symptom | Fix |
| --- | --- |
| `all accounts are cooling down` | check `python -m claudebridge usage`; wait for the reset or add an account |
| `5-hour limit reached` | free-plan quota; resets automatically |
| `session expired` | `python -m claudebridge accounts verify`, then `accounts add` again |
| `cloudflare challenge` | retry; if it persists run `serve --headed` once, then `doctor` |
| `Failed to parse URL from /api/...` | page was not on claude.ai yet — restart the server |
| empty/odd answers | `serve --backend dom`, check `doctor` |
| Claude Code ignores the bridge | `python -m claudebridge install --token <t>`, restart `claude` |
| `Playwright` missing | `pip install -r requirements.txt && python -m playwright install chromium` |

## Testing

```bash
pytest -q                      # offline suite (no network, no quota)
pytest -m slow                 # real Claude Code + MCP end-to-end (mock backend)
CLAUDEBRIDGE_LIVE=1 pytest -m live   # hits claude.ai, spends quota
```

The suite covers the wire format, tool parser, quota parsing, rotation, browser
stealth, the HTTP surface, and live Claude Code flows including MCP and parallel
tool calls.

## Security notes

- Cookies in `data/accounts/*/state.json` are full claude.ai sessions — treat like passwords.
- The server binds `127.0.0.1` by default; set `--token` before exposing it.
- `--host 0.0.0.0` needs a token and a trusted network.
- The admin UI is unauthenticated on localhost; it can add/remove accounts.

## FAQ

**Is this against claude.ai's terms?** It drives the web UI the way a browser does;
Anthropic does not publish a supported web API, so behaviour can change.

**Can I use it without Claude Code?** Yes — any Anthropic-SDK client works; point it at
the base URL.

**Multiple accounts?** `accounts add` again; requests rotate automatically.

**Does it need a visible window?** No. Headless by default; `--headed` only for debugging.

**Why so much text in prompts?** The web model must be told the tool protocol and the
schemas; the bridge trims history, descriptions and tool results to stay in budget.
