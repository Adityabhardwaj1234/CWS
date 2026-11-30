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

- [ ] `python -m claudebridge doctor` → `chromium ok`, `/api/organizations 200`
- [ ] `python -m claudebridge selftest "Reply with exactly: bridge works"`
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
