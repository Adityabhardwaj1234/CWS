# Claude Code compatibility

Claude Code is the primary client. This page lists what it sends, how the bridge
answers, and how each behaviour is verified.

## Verified end-to-end

Run `pytest -m slow` (offline, mock backend) — it drives the real `claude` binary:

| Test | Proves |
| --- | --- |
| `test_claude_code_plain_answer` | streaming reply, `is_error: false` |
| `test_claude_code_tool_roundtrip_writes_file` | `Write` tool call reaches the CLI, file lands on disk |
| `test_claude_code_tool_roundtrip_reads_file` | `Read` call + `tool_result` round trip |
| `test_claude_code_streams_multiple_turns` | two consecutive invocations |
| `test_every_tool_schema_reaches_the_model` | all eager schemas plus the deferred tool list reach the prompt |
| `test_deferred_tool_search_roundtrip` | `ToolSearch` → `<functions>` schema → callable |
| `test_mcp_tool_direct_call` | `mcp__server__tool` call + result |
| `test_parallel_tool_calls_roundtrip` | two `tool_use` blocks in one turn, both results returned |

Live-account equivalents live in `tests/_e2e_real.py` (write / read / bash / continue /
long prompt).

## Tool sets Claude Code 2.x uses

Claude Code does not send every tool eagerly:

- **eager**: `Read`, `Write`, `Edit`, `Bash`, `Grep`, `Glob`, `Agent`, `Skill`,
  `ToolSearch`, plus `DeferredToolPlaceholder`
- **deferred**: `WebFetch`, `WebSearch`, `NotebookEdit`, cron tools, worktree tools,
  sub-agent messaging, and every `mcp__*` tool. Names are listed in a
  `<system-reminder>`; schemas arrive after a `ToolSearch` call as `<functions>` blocks.

The bridge treats both identically: schemas are copied into the `<tools>` section, the
system reminders are preserved verbatim in the user turn, and the `ToolSearch` result
comes back as an ordinary `tool_result`.

## Session handling

Claude Code sends `metadata.session_id` and `x-claude-session-id`. The bridge keeps one
web conversation per session and sends only new messages when the history is an exact
continuation. `--continue` and `--resume` therefore reuse context.

## Settings written by `install`

`python -m claudebridge install` writes into `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8787",
    "ANTHROPIC_AUTH_TOKEN": "<token>",
    "ANTHROPIC_MODEL": "claude-sonnet-4-5-20250929",
    "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4-5-20251001"
  }
}
```

`--remove` strips them again; an invalid file is backed up first. `CLAUDE_CONFIG_DIR` is
honoured.

## Model alias handling

Claude Code sends real Anthropic ids such as `claude-sonnet-4-5-20250929` or
`claude-haiku-4-5-20251001`. These are mapped to the account's live models
(`claude-sonnet-5-5`, `claude-haiku-5-5`, …), and unknown ids fall back to the newest
available Sonnet, so Claude Code keeps working across model renames.

## Known limits

- Extended thinking is requested but the web UI does not expose chain-of-thought, so no
  `thinking` blocks are emitted.
- Prompt caching headers are accepted but there is no server-side cache (the bridge
  still reuses conversations, which is the meaningful part).
- Images and documents are described in text, not uploaded.
- Rate limits are real: a free account allows roughly 30 messages per 5 hours. Give
  Claude Code narrower tool permissions (`--allowedTools`) to spend fewer turns.
