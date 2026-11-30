# Quota, rotation and accounts

## Windows

claude.ai free plans are metered by fixed windows. An over-limit completion returns
`429` with a JSON body describing both windows and when they reset:

```json
{"type":"exceeded_limit","resetsAt":1796044800,"remaining":null,
 "representativeClaim":"five_hour",
 "windows":{"5h":{"status":"exceeded_limit","resets_at":1796044800,"utilization":1.01},
            "7d":{"status":"within_limit","resets_at":1796252400,"utilization":0.04}}}
```

`quota.parse_quota` unwraps it (the message is itself JSON), records the windows and
parks the account until `resetsAt` — not a guessed cooldown.

## Where quota shows up

- `python -m claudebridge usage` — bars and countdowns
- `accounts list`, `doctor`, `/health`, `/usage`, `/admin`
- `429 rate_limit_error` with `retry-after` to API clients
- SSE `error` frames of type `rate_limit_error` mid-stream

## Statuses

| Status | Meaning | Cleared by |
| --- | --- | --- |
| `ok` | usable | — |
| `limited` | quota or repeated failure | reset time, `accounts verify` |
| `needs_login` | session dead | re-check every 3 min, `accounts add` |
| `error` | transient failures | cooldown, `verify` |
| `disabled` | manual | re-enable in the dashboard |

## Rotation

1. busy accounts are skipped (`_inflight`), so parallel requests spread out
2. the account that served the previous turn is preferred for continuity
3. cooling/login accounts are excluded
4. each failed attempt moves to the next account, up to `max_attempts`
5. rotating accounts forces a full prompt (a new web conversation)

## Retries

- 429 with a short reset: retried inline (up to 2×, honouring `retry-after`), and the
  account is parked with its exact reset time
- `CLAUDEBRIDGE_WAIT_QUOTA` (240 s default) makes a request *wait out* a nearby reset
  instead of failing — set it to `18000` to always block through the window
- 429 with a long window: parked, request fails fast with `429`
- Cloudflare/transport errors: retried on another account or the DOM transport
- `login`: account flagged, next account tried

## Cooldowns

| Cause | Default |
| --- | --- |
| quota (no reset known) | `CLAUDEBRIDGE_QUOTA_COOLDOWN`, 5 h |
| transient failure | 45 s, escalates ×3 then disables |
| needs login | re-check every 180 s |

## Adding capacity

```bash
python -m claudebridge accounts add --name spare-1
python -m claudebridge accounts add --name spare-2
```

Each account is an independent session and a separate quota bucket. Ten accounts give
roughly ten times the free throughput.

## Reading `usage`

```
account-5666       limited     5-hour limit reached - resets in 3h18m
  5-hour   101.0% used
  7-day      4.0% used
```

`101%` means the last request pushed past the cap. Wait for the 5-hour reset; the
7-day window is independent and rarely the blocker.

## Practical budgeting

| Workload | Rough messages |
| --- | --- |
| one-line question | 1 |
| Claude Code file edit | 2–3 |
| multi-file refactor | 10+ |
| long agent run | 20+ |

Use `--allowedTools` to cut turns, and `claude -p` for one-shot work.
