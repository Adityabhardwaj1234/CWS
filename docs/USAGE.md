# Usage notes & recipes

Practical commands for running claudebridge day to day.

## Daily loop

```bash
# once per machine
pip install -r requirements.txt
python -m playwright install chromium

# once per account
python -m claudebridge accounts add --name main

# every session
python -m claudebridge serve --token "$(python -c 'import secrets;print(secrets.token_urlsafe(16))')"
python -m claudebridge install --token <that token>
claude
```

Keep `serve` running in its own terminal (or as a service, below). The dashboard at
`/admin` shows whether accounts are healthy and how much quota is left.

## Checking quota before long work

```bash
python -m claudebridge usage
```

```
account-5666       ok           5-hour 62.0% used - resets in 1h12m
  5-hour    62.0% used
  7-day      4.0% used
```

Free plan: ~30 messages per 5 hours. A big Claude Code task can use several messages
per turn, so budget accordingly and add accounts to spread load:

```bash
python -m claudebridge accounts add --name backup-1
python -m claudebridge accounts add --name backup-2
```

## Keeping it running (Windows)

`run.bat` starts the server with sane defaults. To autostart, create a shortcut in
`shell:startup`:

```
powershell -WindowStyle Hidden -Command "cd C:\path\to\CWS; python -m claudebridge serve --token secret"
```

## Keeping it running (Linux/macOS)

`~/.config/systemd/user/claudebridge.service`:

```ini
[Unit]
Description=claudebridge
After=network.target

[Service]
WorkingDirectory=%h/CWS
Environment=CLAUDEBRIDGE_TOKEN=secret
ExecStart=%h/CWS/.venv/bin/python -m claudebridge serve
Restart=always

[Install]
WantedBy=default.target
```

```bash
systemctl --user enable --now claudebridge
```

## Pointing other clients at it

Any Anthropic SDK works:

```python
from anthropic import Anthropic

client = Anthropic(base_url="http://127.0.0.1:8787", api_key="secret")
print(client.messages.create(
    model="claude-sonnet-4-5-20250929",
    max_tokens=256,
    messages=[{"role": "user", "content": "hello"}],
).content[0].text)
```

```bash
curl -N http://127.0.0.1:8787/v1/messages \
  -H "x-api-key: secret" -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-5-20250929","max_tokens":128,"stream":true,
       "messages":[{"role":"user","content":"hi"}]}'
```

## Tool-calling recipes

Force a tool:

```json
{"tool_choice": {"type": "tool", "name": "Read"}, "...": "..."}
```

Ban tools for a turn: `{"tool_choice": {"type": "none"}}`.
Let it choose: `{"tool_choice": {"type": "auto"}}` (default).

Cut output:

```json
{"stop_sequences": ["\n\nUser:"], "max_tokens": 400}
```

Multi-turn with tool results: append the assistant `tool_use` block and a user
`tool_result` block exactly as the Anthropic API documents; the bridge keeps a web
conversation and sends only the new messages after the first turn.

## Dashboards and diagnostics

```bash
python -m claudebridge doctor              # environment + browser + API probe
python -m claudebridge selftest "hi"       # one prompt through the whole pipeline
python -m claudebridge models --refresh    # discover what this account may use
python -m claudebridge accounts verify     # re-check logins
```

## Resetting a stuck account

```bash
python -m claudebridge accounts verify     # clears false positives
python -m claudebridge accounts remove main && python -m claudebridge accounts add --name main
```

## Backups

The whole state is `data/`:

```bash
cp -r data data-backup
```

`data/accounts/*/state.json` holds live cookies — store copies encrypted if you share
the machine.

## Debugging

```bash
CLAUDEBRIDGE_LOG_LEVEL=DEBUG python -m claudebridge selftest "hi"   # SSE frames, prompts
CLAUDEBRIDGE_DUMP_PROMPTS=./prompts python -m claudebridge serve    # write every prompt
```

`--backend dom` drives the visible UI instead of the in-page API; useful to compare.
`--backend mock` runs fully offline for protocol work.
