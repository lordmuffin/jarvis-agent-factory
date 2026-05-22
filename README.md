# Jarvis Agent Factory

A single-host dispatcher that fronts multiple Telegram bot identities and
routes each inbound message to a per-agent headless [Claude Code]
(`claude -p`) runtime. Built to run as a `pve-compose` LXC container in a
homelab; the long-poll loops, session store, and `claude -p` subprocess
calls all happen in one Python process.

## Status

**Phase A + B + C landed.** One-bot thin slice → `factory` CLI for new
agents + SIGHUP hot reload → per-agent vault subset sync via rsync, with
sync_in at startup/reload and sync_out from cron. Next up is the homelab
PR: `lxc.json`, `docker-compose.yml`, and `deploy-lxc.yaml` edits in
`np-home-homelab`.

## Layout

```
src/jarvis_agent_factory/
  main.py             entrypoint — loads registry, supervisor, signal handlers
  supervisor.py       owns the live poller set; reload() diffs registry vs. running
  ingress.py          per-bot Telegram getUpdates loop + sendMessage
  dispatcher.py       allowlist gate, per-chat queue, semaphore, interim "working…"
  runtime.py          claude -p subprocess wrapper (--resume aware)
  registry.py         agents.toml parser
  sessions.py         sqlite session_id store
  secrets.py          op:// resolver + item-create via 1Password Connect HTTP
  factory.py          operator CLI — create / list / validate / reload
  vaultsync.py        rsync-backed sync_in/sync_out + CLI for cron
  pidfile.py          writes/reads $JAF_DATA_DIR/jaf.pid so factory can SIGHUP
  logging_setup.py    structlog JSON + bot/chat context vars
deploy/
  Dockerfile          two-stage build; ships claude-code CLI + rsync + cron
  entrypoint.sh       waits for op-connect, starts crond, execs dispatcher
  crontab             */5 sync_out --all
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

```bash
uv run factory create
```

Interactive — prompts for name, purpose, vault paths, chat allowlist,
allowed tools, then asks for a fresh BotFather token. Validates the token
with `getMe`, writes the secret to 1Password (`op://HomeLab/Jarvis-Agent-<name>/token`),
generates `system_prompts/<name>.md`, appends a `[[agent]]` row to
`agents.toml`, and sends SIGHUP to the running dispatcher so the new bot
starts polling immediately.

Other subcommands:

- `factory list` — show every agent in the registry.
- `factory validate <name>` — re-check the bot token by re-resolving from
  Connect and calling `getMe`.
- `factory reload` — send SIGHUP to the running dispatcher (no-op if no
  pidfile / stale PID).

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

## Vault sync

Each agent owns a list of rsync-style glob patterns (its
`vault_subset_manifest`). At process start (and after `factory create`
hot reload), the supervisor runs `sync_in` for that agent:

1. Enumerate files under `$JAF_VAULT_MASTER` matching any pattern.
2. `rsync -a --files-from=- master/ agent.vault_dir/` — copies only those
   files into the agent's working directory.
3. Prune orphans: anything in the agent's dir not in the matched set is
   deleted (this is what the plan calls `--delete-excluded`).

A cron entry inside the container runs `sync_out` every 5 minutes:

1. Enumerate files under the AGENT's dir matching the manifest.
2. Rsync them back to master.
3. **No deletions.** If an agent removed a file, master is not touched —
   too easy to lose data otherwise. Manually clean master when retiring
   an agent.

Per-path ownership is enforced *by the matching step itself*: a file
that doesn't match the manifest never lands in either `--files-from`
list, so it never moves. The `factory create` flow also refuses to
register a new agent whose manifest overlaps an existing one.

Manual sync:

```bash
uv run python -m jarvis_agent_factory.vaultsync sync_in --all
uv run python -m jarvis_agent_factory.vaultsync sync_out --name scheduler
```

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

36 tests covering registry parsing, sessions roundtrip, runtime
subprocess behavior (against a fake `claude` binary), dispatcher
serialization/allowlist gating, supervisor hot-reload diff logic, the
factory CLI, and vaultsync sync_in/sync_out (real rsync against tmp
dirs — confirms per-path filtering, orphan pruning, and no-delete on
sync_out).
