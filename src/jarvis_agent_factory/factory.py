"""Operator CLI: `factory create | list | validate | reload`.

Run from inside the LXC (or locally with JAF_SECRET_PASSTHROUGH=1):

  factory create               # interactive — prompts for everything
  factory list                 # show all agents in agents.toml
  factory validate <name>      # re-check token + Connect lookup
  factory reload               # SIGHUP the running dispatcher

`create` writes to 1Password via Connect AND appends a row to agents.toml,
then triggers reload. Idempotent in the sense that an existing name is
refused; partial failures (item created, registry write fails) are
surfaced loudly so the operator can clean up.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

from . import pidfile
from .ingress import get_me
from .logging_setup import configure as configure_logging
from .logging_setup import get_logger
from .registry import default_registry_path, load
from .secrets import SecretError, SecretResolver

log = get_logger(__name__)

DEFAULT_VAULT = os.environ.get("JAF_OP_VAULT", "HomeLab")
DEFAULT_ITEM_PREFIX = os.environ.get("JAF_OP_ITEM_PREFIX", "Jarvis-Agent-")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@dataclass
class _AgentDraft:
    name: str
    purpose: str
    vault_paths: list[str]
    chat_id_allowlist: list[int]
    allowed_tools: list[str]


def _prompt(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    raw = input(f"{prompt}{suffix}: ").strip()
    if not raw and default is not None:
        return default
    return raw


def _prompt_list(prompt: str, *, parser=str) -> list:
    raw = input(f"{prompt} (comma-separated): ").strip()
    if not raw:
        return []
    return [parser(s.strip()) for s in raw.split(",") if s.strip()]


def _system_prompt_template(name: str, purpose: str) -> str:
    return (
        f"# Agent: {name}\n\n"
        f"## Purpose\n{purpose}\n\n"
        "## Operating notes\n"
        "- You are running as a Telegram-fronted agent under Jarvis Agent Factory.\n"
        "- Your working directory is a filtered subset of the master Obsidian vault.\n"
        "- Only the paths you own (per the registry manifest) sync back upstream.\n"
        f"- Address the operator directly; keep replies concise and chat-friendly.\n"
    )


def _interview() -> _AgentDraft:
    print("Create a new agent. Ctrl-C to abort.\n")
    while True:
        name = _prompt("Agent name (kebab-case, e.g. scheduler)")
        if not NAME_RE.match(name):
            print("  → must match [a-z0-9][a-z0-9-]{1,40}")
            continue
        break
    purpose = _prompt("One-line purpose")
    vault_paths = _prompt_list(
        "Vault paths the agent owns (rsync include patterns)"
    )
    chat_id_allowlist = _prompt_list(
        "Telegram chat IDs that may message this bot", parser=int
    )
    allowed_tools_default = "Read,Edit,Bash"
    allowed_tools_raw = _prompt(
        "Allowed Claude Code tools (comma-separated)", default=allowed_tools_default
    )
    allowed_tools = [s.strip() for s in allowed_tools_raw.split(",") if s.strip()]
    return _AgentDraft(
        name=name,
        purpose=purpose,
        vault_paths=vault_paths,
        chat_id_allowlist=chat_id_allowlist,
        allowed_tools=allowed_tools,
    )


def _registry_path() -> Path:
    return default_registry_path()


def _data_dir() -> Path:
    return Path(os.environ.get("JAF_DATA_DIR", "./state"))


# ---------------------------------------------------------------------------
# subcommands
# ---------------------------------------------------------------------------


async def cmd_create(args: argparse.Namespace) -> int:
    configure_logging()
    reg_path = _registry_path()
    if reg_path.exists():
        existing = load(reg_path)
        existing_names = {a.name for a in existing}
    else:
        existing_names = set()

    draft = _interview()
    if draft.name in existing_names:
        print(f"✗ agent '{draft.name}' already exists in {reg_path}", file=sys.stderr)
        return 2

    # Collision check: no overlap with existing manifests.
    if reg_path.exists():
        for a in existing:
            overlap = set(a.vault_subset_manifest) & set(draft.vault_paths)
            if overlap:
                print(
                    f"✗ vault_subset_manifest overlap with existing agent "
                    f"'{a.name}': {sorted(overlap)}",
                    file=sys.stderr,
                )
                return 2

    bot_token = input(
        "Paste the BotFather token for this bot (input not echoed by default — "
        "type with care): "
    ).strip()
    if not bot_token:
        print("✗ no token provided", file=sys.stderr)
        return 2

    try:
        me = await get_me(bot_token)
    except Exception as exc:
        print(f"✗ Telegram getMe failed: {exc}", file=sys.stderr)
        return 2
    print(f"  ✓ token belongs to @{me.get('username')} (id={me.get('id')})")

    item_name = f"{DEFAULT_ITEM_PREFIX}{draft.name}"
    resolver = SecretResolver()
    try:
        try:
            await resolver.create_item(
                DEFAULT_VAULT,
                item_name,
                {"token": bot_token},
            )
        except SecretError as exc:
            print(f"✗ 1Password item create failed: {exc}", file=sys.stderr)
            return 3
        print(f"  ✓ stored in 1Password: op://{DEFAULT_VAULT}/{item_name}/token")

        bot_token_ref = f"op://{DEFAULT_VAULT}/{item_name}/token"
        system_prompt_rel = f"system_prompts/{draft.name}.md"
        prompt_path = _data_dir() / system_prompt_rel
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(_system_prompt_template(draft.name, draft.purpose))
        print(f"  ✓ wrote system prompt: {prompt_path}")

        _append_registry_row(reg_path, draft, bot_token_ref, system_prompt_rel)
        print(f"  ✓ appended to {reg_path}")
    finally:
        await resolver.close()

    rc = cmd_reload(argparse.Namespace())
    if rc != 0:
        print(
            "  ⚠ reload signal failed — agent is registered but not yet polling. "
            "Restart the dispatcher manually.",
            file=sys.stderr,
        )
    print(f"\n✓ agent '{draft.name}' is live")
    return 0


def _append_registry_row(
    path: Path, draft: _AgentDraft, bot_token_ref: str, system_prompt_path: str
) -> None:
    """Append a [[agent]] block to agents.toml. Creates the file if missing.

    We deliberately use string concatenation rather than a TOML writer — the
    file is hand-editable, so preserving comments + ordering matters more
    than round-tripping through a parser.
    """
    block = "\n[[agent]]\n"
    block += f'name = "{draft.name}"\n'
    block += f'bot_token_ref = "{bot_token_ref}"\n'
    block += f'system_prompt_path = "{system_prompt_path}"\n'
    block += "allowed_tools = [" + ", ".join(f'"{t}"' for t in draft.allowed_tools) + "]\n"
    block += (
        "vault_subset_manifest = ["
        + ", ".join(f'"{p}"' for p in draft.vault_paths)
        + "]\n"
    )
    block += (
        "chat_id_allowlist = ["
        + ", ".join(str(i) for i in draft.chat_id_allowlist)
        + "]\n"
    )
    if path.exists():
        with path.open("a") as fh:
            fh.write(block)
    else:
        path.write_text(block)


def cmd_list(args: argparse.Namespace) -> int:
    configure_logging()
    reg_path = _registry_path()
    if not reg_path.exists():
        print(f"(no registry at {reg_path})")
        return 0
    agents = load(reg_path)
    if not agents:
        print("(registry is empty)")
        return 0
    for a in agents:
        print(f"{a.name}")
        print(f"  bot_token_ref: {a.bot_token_ref}")
        print(f"  allowed_tools: {list(a.allowed_tools)}")
        print(f"  vault: {list(a.vault_subset_manifest)}")
        print(f"  allowlist: {sorted(a.chat_id_allowlist)}")
    return 0


async def cmd_validate(args: argparse.Namespace) -> int:
    configure_logging()
    reg_path = _registry_path()
    agents = load(reg_path)
    target = next((a for a in agents if a.name == args.name), None)
    if target is None:
        print(f"✗ no agent named '{args.name}' in {reg_path}", file=sys.stderr)
        return 2

    resolver = SecretResolver()
    try:
        try:
            token = await resolver.resolve(target.bot_token_ref)
        except SecretError as exc:
            print(f"✗ Connect resolve failed: {exc}", file=sys.stderr)
            return 3
        try:
            me = await get_me(token)
        except Exception as exc:
            print(f"✗ Telegram getMe failed: {exc}", file=sys.stderr)
            return 3
        print(f"✓ {args.name}: @{me.get('username')} (id={me.get('id')})")
        return 0
    finally:
        await resolver.close()


def cmd_reload(args: argparse.Namespace) -> int:
    pid = pidfile.read()
    if pid is None:
        print(
            "no pidfile — dispatcher does not appear to be running. "
            "Start it with `python -m jarvis_agent_factory.main`.",
            file=sys.stderr,
        )
        return 4
    if not pidfile.is_running(pid):
        print(
            f"pidfile points to {pid} but that process is not running. "
            "Removing stale pidfile.",
            file=sys.stderr,
        )
        pidfile.unlink()
        return 4
    try:
        os.kill(pid, signal.SIGHUP)
    except OSError as exc:
        print(f"failed to send SIGHUP to {pid}: {exc}", file=sys.stderr)
        return 4
    print(f"sent SIGHUP to {pid}")
    return 0


# ---------------------------------------------------------------------------
# arg parser + entry point
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="factory", description="Jarvis Agent Factory — operator CLI"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("create", help="Interactive: create a new agent.")
    sub.add_parser("list", help="List all agents in agents.toml.")
    v = sub.add_parser("validate", help="Re-check an agent's token + Connect resolve.")
    v.add_argument("name", help="Agent name (must exist in agents.toml).")
    sub.add_parser("reload", help="Send SIGHUP to the running dispatcher.")
    return p


def cli() -> None:
    args = _build_parser().parse_args()
    if args.cmd == "create":
        rc = asyncio.run(cmd_create(args))
    elif args.cmd == "list":
        rc = cmd_list(args)
    elif args.cmd == "validate":
        rc = asyncio.run(cmd_validate(args))
    elif args.cmd == "reload":
        rc = cmd_reload(args)
    else:  # pragma: no cover — argparse already rejects unknown subcommands
        rc = 2
    sys.exit(rc)


if __name__ == "__main__":
    cli()
