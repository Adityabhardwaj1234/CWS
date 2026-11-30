# Changelog

## 1.0.0

First release.

### Client surface

- Anthropic Messages API: `/v1/messages` (SSE + JSON), `count_tokens`, `/v1/models`,
  `/v1/models/{id}`, `/usage`, `/health`, `/api/hello`
- streaming tool calls: `content_block_start` / `input_json_delta` / `content_block_stop`
- parallel tool calls in one turn
- Claude Code 2.x deferred tools: `ToolSearch` + `<functions>` results pass through
- MCP tools (`mcp__server__tool`)
- `tool_choice` (`auto`/`any`/`tool`/`none`), `stop_sequences`, `max_tokens`
- images/documents and `thinking`/`cache_control` accepted
- conversation reuse for `--continue` / `--resume`, delta prompts
- model alias resolution (`claude-sonnet-4-5-20250929` → live model)

### Runtime

- headless Chromium via `--headless=new` with a build-matching user agent
- stealth limited to safe tells; no `expose_binding` (Cloudflare trips on it)
- interstitial detection, reload/backoff, API warm-up, re-navigate retry
- cookie rotation persisted on every drop
- API transport with 40 ms→300 ms adaptive buffer polling + DOM fallback with breaker

### Accounts and quota

- multi-account rotation, busy-skipping, continuity preference
- parsed 429 quota payloads (5 h / 7 d windows) with exact reset times
- parking until reset, `429 rate_limit_error` + `retry-after`, optional waiting
- `usage` CLI, `/usage`, dashboard bars, `doctor` reporting
- login expiry self-heal with periodic re-checks

### Tooling

- CLI: `serve`, `accounts add|import|list|verify|remove`, `models`, `usage`, `doctor`,
  `selftest`, `install`, `protocol`
- admin dashboard with quota, models, stats, login jobs
- 194 offline tests, 11 real Claude Code + MCP end-to-end tests

### Documentation

- README plus `docs/`: usage, API, Claude Code compatibility, tool protocol, quota,
  Cloudflare findings, troubleshooting, architecture
