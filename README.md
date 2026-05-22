# Jarvis Agent Factory

A single-host dispatcher that fronts multiple Telegram bot identities and
routes each inbound message to a per-agent headless [Claude Code]
(`claude -p`) runtime. Built to run as a `pve-compose` LXC container in a
homelab; the long-poll loops, session store, and `claude -p` subprocess
calls all happen in one Python process.

## Status

**Phase A — thin slice.** One bot, end-to-end, with session resume across
restarts. The factory CLI, hot reload, and vault sync are Phase B / C — see
`/home/lordmuffin/.claude/plans/build-jarvis-agent-frolicking-thacker.md`.

## Layout

```
src/jarvis_agent_factory/
  main.py             entrypoint — loads registry, starts one poller per agent
  ingress.py          per-bot Telegram getUpdates loop + sendMessage
  dispatcher.py       allowlist gate, per-chat queue, semaphore, interim "working…"
  runtime.py          claude -p subprocess wrapper (--resume aware)
  registry.py         agents.toml parser
  sessions.py         sqlite session_id store
  secrets.py          op:// resolver via 1Password Connect HTTP API
  logging_setup.py    structlog JSON + bot/chat context vars
```

## Setup

### Local dev (no container, no 1Password Connect)

```bash
uv sync
cp agents.toml.example agents.toml   # then edit to your taste
export CLAUDE_CODE_OAUTH_TOKEN="$(claude setup-token | jq -r ...)"   # one-time

# Bypass 1Password Connect for local testing — feed token values inline:
export JAF_SECRET_PASSTHROUGH=1
export JAF_SECRET_OVERRIDES='{"op://HomeLab/Jarvis-Agent-Scheduler/token":"<your-bot-token>"}'

uv run python -m jarvis_agent_factory.main
```

### Container (Phase B+, not built yet)

The container reads `CLAUDE_CODE_OAUTH_TOKEN`, `OP_CONNECT_HOST`, and
`OP_CONNECT_TOKEN` from a `.env` materialized by the homelab's
`deploy-lxc.yaml` GH-Actions workflow from 1Password vault `HomeLab`. Each
agent's bot token is stored as a per-agent item:
`op://HomeLab/Jarvis-Agent-<name>/token`. The dispatcher resolves these
over HTTP against the existing `op-connect` LXC (CTID 306,
`192.168.1.109:8080`) at startup and on hot reload — no `op` CLI bundled.

## Adding an agent

Until Phase B's `factory create` CLI lands:

1. Create the bot via [BotFather](https://t.me/BotFather), copy the token.
2. Store it in 1Password: vault `HomeLab`, item `Jarvis-Agent-<name>`,
   field `token`.
3. Append a `[[agent]]` block to `agents.toml`. See `agents.toml.example`.
4. Restart the process (hot reload arrives in Phase B).

## Session persistence

Two state artifacts must live on a persistent volume:

- `sessions.db` (sqlite, default `$JAF_DATA_DIR/sessions.db`) — maps
  `(bot_id, chat_id) → session_id`.
- `~/.claude/` — Claude Code's own session store. In the container this
  will be bind-mounted to `/data/claude`.

On inbound: look up `session_id`; if present, subprocess is invoked with
`--resume <id>`; otherwise a fresh session starts and the new id is parsed
out of `claude -p --output-format json`'s output and persisted.

## Concurrency & timeouts

- Global cap: 3 concurrent `claude -p` subprocesses.
- Per-chat serialization via `asyncio.Queue` — no interleaved turns inside
  one Telegram chat.
- Per-turn timeout: 5 minutes. Subprocess is `kill()`ed on timeout.
- Interim "⏳ still working…" message at 10s (cancelled if reply lands
  first).

## v1 limitations

- One process fronting N pollers. A crash drops every bot until the
  container restarts. Accepted for v1.
- No multi-tenant `claude -p` isolation beyond per-agent cwd. All
  subprocesses share `~/.claude` and the same OAuth token.
- BotFather has no API; new agents require pasting a fresh token by hand.
- Per-path ownership is enforced by the rsync include filter (Phase C),
  not by filesystem permissions.

## Tests

```bash
uv run pytest -q
uv run ruff check src/ tests/
```

15 tests covering registry parsing, sessions roundtrip, runtime
subprocess behavior (against a fake `claude` binary), and dispatcher
serialization/allowlist gating.
