# Tool protocol

The claude.ai web UI has no function calling, so the bridge teaches the model a text
protocol and converts the result back into real `tool_use` blocks. Claude Code never
knows the difference.

## Prompt side

`toolproto.TOOL_PROTOCOL` is prepended to every request that carries tools:

```
# Tool protocol (strict)

You are the reasoning engine behind an API client. The client executes tools for you.
When you want to use tools, END YOUR TURN with exactly one XML block:

<tool_calls>
[{"name": "Read", "input": {"file_path": "C:/some/file.txt"}}]
</tool_calls>

1. `input` must be valid JSON that satisfies the tool's JSON schema.
2. Put the block at the very end of your message, never inside a code fence.
...
```

Tool schemas follow in a `<tools>` JSON array built from the exact schemas the client
sent. `tool_choice` appends a constraint line (`MUST call the tool \`X\``); `none`
drops tools entirely.

## Parse side

`ToolStreamParser` is fed raw model text and emits either text or `ToolCall`s.

- text is released as soon as it cannot be a marker prefix
- marker suffixes are held back at most one block
- accepted openers: `<tool_calls>`, `<tool_call>`, `<function_calls>`, `<tool_uses>`,
  ```` ```tool_calls ```` and friends
- inside, the payload is parsed as a JSON array, a single object, a wrapper
  (`{"tool_calls": [...]}`), `<invoke name="…"><parameter …>` XML, or bare
  `{"name": …}` fragments
- truncated or slightly malformed JSON is repaired (balance tracking, string escapes)
- one block may hold many calls and they all become separate blocks

## Wire side

Each `ToolCall` becomes:

```
event: content_block_start   {"content_block": {"type": "tool_use", "id": "toolu_…", "name": "Bash", "input": {}}}
event: content_block_delta   {"delta": {"type": "input_json_delta", "partial_json": "{…}"}}
event: content_block_stop
```

and `stop_reason` becomes `tool_use`. Tool ids are deterministic hashes of
name+input, so retries of the same call are idempotent for the client.

## Results back

Clients return `tool_result` blocks in the next user message; `transcript.py` renders
them as

```
<tool_result tool_use_id="toolu_…">…</tool_result>
```

trimmed to `max_tool_result_chars` (12 000) from the middle outward, keeping the start
and end of large outputs.

## Why a text protocol

- works on every model the web UI offers, including ones without JSON modes
- survives UI changes (no DOM scraping of special blocks)
- streams: no waiting for the whole answer before the first tool call

## Guarantees

| Case | Behaviour |
| --- | --- |
| Block inside a fence | parsed (fences stripped) |
| Block split over chunks | parsed |
| Two calls in one array | two `tool_use` blocks |
| Trailing prose after the block | prose dropped, block kept |
| Broken JSON | repaired; unrepairable → text passthrough |
| No block | plain text answer, `stop_reason: end_turn` |
