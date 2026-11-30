# HTTP API reference

The bridge implements the subset of the Anthropic Messages API that Claude Code and
normal SDK clients use. Wire shapes, SSE frame names and error types match Anthropic's
so existing clients work unchanged.

Auth: `x-api-key: <token>` **or** `Authorization: Bearer <token>`. If the server was
started without `--token`, auth is off.

Base URL: `http://127.0.0.1:8787`

---

## POST /v1/messages

```json
{
  "model": "claude-sonnet-4-5-20250929",
  "max_tokens": 1024,
  "messages": [{"role": "user", "content": "list the files here"}],
  "system": "be terse",
  "tools": [{"name": "Bash", "description": "run a command",
             "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
  "tool_choice": {"type": "auto"},
  "stop_sequences": ["STOP"],
  "stream": true,
  "metadata": {"user_id": "u-1"},
  "thinking": {"type": "enabled", "budget_tokens": 4000}
}
```

| Field | Handling |
| --- | --- |
| `model` | resolved to a model the account can use (id → name → family → newest) |
| `messages` | full Anthropic block format; `tool_use` / `tool_result` / `image` / `text` all accepted |
| `system` | string or block list, rendered first |
| `tools` | passed through with schemas (built-in, deferred, `mcp__*`) |
| `tool_choice` | `auto`, `any`, `tool`, `none` — enforced by prompt constraints |
| `stop_sequences` | output cut at the first match, `stop_reason: "stop_sequence"` |
| `max_tokens` | output trimmed, `stop_reason: "max_tokens"` |
| `stream` | `true` = SSE, `false` = single JSON body |
| `thinking`, `temperature`, `top_p`, `top_k`, `cache_control`, `metadata` | accepted; used where the web UI allows |

### Streaming response

```
event: message_start
data: {"type":"message_start","message":{"id":"msg_…","type":"message","role":"assistant","model":"…","content":[],"stop_reason":null,"usage":{"input_tokens":812,"output_tokens":1}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Here"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: content_block_start
data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_…","name":"Bash","input":{}}}

event: content_block_delta
data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"command\":\"ls\"}"}}

event: content_block_stop
data: {"type":"content_block_stop","index":1}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"tool_use","stop_sequence":null},"usage":{"output_tokens":31}}

event: message_stop
data: {"type":"message_stop"}
```

`event: ping` is sent every 15 s while the model is quiet.

### Errors

```json
{"type": "error", "error": {"type": "rate_limit_error", "message": "claude.ai quota exhausted - retry in 42m"}}
```

| Status | `error.type` | When |
| --- | --- | --- |
| 400 | `invalid_request_error` | bad JSON / missing messages |
| 401 | `authentication_error` | bad or missing token |
| 429 | `rate_limit_error` | free-plan window exhausted (`retry-after` header) |
| 529 | `overloaded_error` | all accounts cooling down or needing login |
| 500 | `api_error` | unexpected failure |

Mid-stream failures arrive as an `event: error` frame with the same body.

## POST /v1/messages/count_tokens

```json
{"input_tokens": 902}
```

Estimates the rendered prompt (`~3.6 chars/token`), matching what the bridge will send.

## GET /v1/models

```json
{"data": [{"id": "claude-sonnet-5-5", "display_name": "Sonnet 5.5", "family": "sonnet", "available": true, "source": "picker"}]}
```

Live list scraped from the account's picker; `available: false` marks locked models.

## GET /v1/models/{id}

Resolves one id/alias to a concrete model, `404` if the catalog is empty.

## GET /usage

```json
{"accounts": [{"name": "main", "status": "limited", "reset_in": 11340,
               "quota": {"exhausted": true, "window": "5h", "reset_in": 11340,
                          "windows": [{"window": "5h", "utilization": 1.01}]}}]}
```

## GET /health

```json
{"status": "ok", "version": "1.0.0", "backend": "auto",
 "accounts": {"total": 1, "usable": 1, "limited": 0, "needs_login": 0}, "models": 13}
```

## GET/HEAD /api/hello

Some Claude Code builds probe this before their first request: `{"status": "ok"}`.

## CORS

All origins allowed, `anthropic-ratelimit-*` and `retry-after` exposed, so browser
clients can call the bridge directly.

## Notes

- `POST /v1/complete` (legacy text completions) is not implemented.
- Sessions are keyed by `x-session-id` / `x-claude-session-id` / `metadata.user_id`, so
  multi-turn clients keep one web conversation.
- History is trimmed to `CLAUDEBRIDGE_MAX_HISTORY_CHARS`; older turns are summarised
  away rather than rejected.
