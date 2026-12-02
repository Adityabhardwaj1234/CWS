# Verification checklist

What is proven, how, and what still needs a live run.

## Automated (run anytime, no quota)

```bash
pytest -q            # 194 offline tests
pytest -m slow       # 11 real Claude Code + MCP end-to-end tests (mock backend)
```

Covered: wire frames, tool streaming/repair, parallel calls, deferred `ToolSearch`,
MCP round-trip, quota parsing/parking/waiting, rotation, headers/auth, prompt
budgeting, transcript rendering, model resolution, dashboard, CLI, browser stealth
constants, and full Claude Code runs including file writes and reads.

Marked done in code review:

- [x] headless (`--headless=new`) navigation + API access
- [x] Cloudflare interstitial handling, warm-up, re-navigate retry
- [x] no `expose_binding` anywhere
- [x] open-ended model discovery from the picker (all transports)
- [x] quota parsed from 429, parked with exact reset, surfaced everywhere
- [x] `/v1/messages` streaming, `count_tokens`, `/v1/models[/{id}]`, `/usage`, CORS
- [x] `tool_choice`, `stop_sequences`, `max_tokens` semantics
- [x] docs, changelog, licence, gitignore

## Live (needs an account with quota left)

Check first:

```bash
python -m claudebridge usage      # wait for 5-hour reset if `limited`
```

_Run 2026-11-30 16:09 (account limited, 2h41m left in the window):_

- [x] `python -m claudebridge doctor` → `chromium ok`, `/api/organizations 200`, cookies
      valid, headless. Browser + API reachable while the quota is spent.
- [x] live `/health`, `/v1/models` (13 models from the picker), `/usage`
- [x] live `POST /v1/messages` while limited → `event: error` with
      `rate_limit_error`, `retry in 155m`, account parked at the parsed reset
      (`resets_at` 1796044800) — no hang, no 529
_Run 2026-11-30 18:11 (window had reset, quota live):_

- [x] `selftest "Reply with exactly: bridge works"` → `bridge works` in 35 s
- [x] `--backend dom` selftest → `dom works` in 22 s
- [x] `tests/_e2e_real.py` **write / read / bash all ok** with the real Claude Code CLI
      (`hello.txt` created with `bridge works`, secret read back, `bash-works` output)
- [ ] `continue` / `long` scenarios — these hit 429; the free 5-hour window ran out
      after the three scenarios above (~4 messages). Rerun when `usage` is clear.
- [ ] `CLAUDEBRIDGE_BACKEND=dom python -m claudebridge selftest "Reply with exactly: dom works"`
- [ ] `python tests/_e2e_real.py` → write / read / bash / continue / long all `ok: true`
      plus `hello.txt` containing `bridge works`
- [ ] `claude -p "read README.md and list the doc files" --allowedTools "Read,Glob"`
- [ ] real MCP run: `claude mcp add bridge-test -- python tests/mcp_echo_server.py`,
      then ask for `bridge_add(20, 22)` → `42`
- [ ] `claude --continue` remembers context across invocations
- [ ] dashboard `/admin` shows live quota bars and clears when the window resets

## Regression watch

- [ ] second account rotates in when the first hits 429
- [ ] `accounts verify` clears a false `needs_login`
- [ ] restart mid-session reuses the stored conversation (no duplicate history)
- [ ] `pytest -q` and `pytest -m slow` still green after any live debugging
