# Architecture

## Request path

```
Claude Code
   │  POST /v1/messages  (SSE)
   ▼
server.py ── auth ── validate (schema.py) ── resolve model (models.py)
   │
   ▼
engine.py
   │  session key (x-session-id / user_id / fingerprint)
   │  account choice (accounts.py: skip cooling/busy, spread load)
   │  reuse decision → full prompt or delta prompt (transcript.py)
   │  prompt = protocol + tools + system + history + turn (toolproto.py)
   ▼
transport (auto → api.py, fallback dom.py)
   │  in-page fetch()/DOM drive of claude.ai
   ▼
claude.ai  ── SSE ──▶ parser (toolproto.ToolStreamParser) ──▶ RunEvent
   │
   ▼
wire.MessageStream ──▶ Anthropic SSE frames ──▶ client
```

Side buffers: conversation id, message count and prefix hash per session (for safe
delta reuse), quota snapshots per account, stats for the dashboard.

## Modules

| Module | Responsibility |
| --- | --- |
| `server.py` | FastAPI routes, auth, SSE plumbing, admin, `/usage`, `/health` |
| `engine.py` | the turn machine: rotation, reuse, timeouts, stop/max_tokens, retries |
| `transcript.py` | renders system/tools/history/tool results into budgeted text |
| `toolproto.py` | protocol prompt + streaming parser (XML, fenced, JSON, invoke, repairs) |
| `wire.py` | SSE frame builder + non-streaming accumulator (shared, so they cannot drift) |
| `quota.py` | parses the 429 quota payload (5 h / 7 d windows) |
| `models.py` | catalog, picker discovery, dedupe, resolution, cache |
| `accounts.py` | account store, statuses, cooldowns, quota snapshots |
| `browser.py` | Chromium lifecycle, stealth JS, navigation, challenge waits, cookie save |
| `transport/base.py` | transport protocol, `ChatEvent`, `TransportError` |
| `transport/api.py` | fast in-page `fetch()` transport with buffer polling |
| `transport/dom.py` | UI-driving fallback (types, clicks, reads transcript) |
| `transport/mock.py` | offline transport for tests |
| `admin_ui.py` | dashboard HTML/JS |
| `cli.py` | `serve`, `accounts`, `usage`, `doctor`, `selftest`, `install`, `protocol` |

## Transports and the breaker

`AutoTransport` prefers `api` and trips to `dom` after two protocol/http/network
failures in a window, then resets. `api` is ~1 s per turn; `dom` is slower but survives
UI changes to the JSON API.

## Why polling instead of `expose_binding`

Playwright's `page.expose_binding` registers a CDP binding that leaves detectable
globals on `window`. Cloudflare's challenge script flags them and starts answering
every XHR with a challenge. The API transport therefore pushes SSE frames into
`window.__cbQ` and Python drains it every 80 ms with `page.evaluate`. Init scripts are
fine (they do not add bindings).

## Streaming tool parsing

`ToolStreamParser` holds back only the bytes that could still be a protocol marker, so
normal text streams immediately. A completed block is parsed to `ToolCall`s (one or
many), each emitted as a `tool_use` block with `input_json_delta`. Fences, `<invoke>`
XML, bare trailing JSON and truncated JSON are all repaired.

## Conversation reuse

Each session stores `conversation_id`, `message_count`, `prefix_hash`. If the incoming
history has the stored messages as an exact prefix on the same account, only the new
tail is sent (delta mode). If history was edited, the account rotated, or the prefix
hash fails, a full prompt creates a fresh web conversation.

## Failure handling

- classify: `login` → needs-login, `quota` → parked until the parsed reset, else
  failure counter + cooldown
- after `max_attempts` or with output already streamed → stop cleanly
- timeouts: `first_token_timeout` (90 s) then `request_timeout` (300 s)
- Cloudflare: navigate → wait for clear → warm the API → one re-navigate → error

## State layout

```
data/
  accounts.json            account records (no secrets)
  accounts/<id>/state.json cookies
  models.json              model cache
```

## Design rules

1. One request per account at a time (`AccountPage.lock`), so pages never interleave.
2. Wire frames are produced by one accumulator for both stream and non-stream paths.
3. Tools are never hard-coded — always rendered from the client's schemas.
4. Anything that can be measured (quota, latency, failures) is recorded and shown.
5. The DOM transport is the compatibility net, not the primary path.
