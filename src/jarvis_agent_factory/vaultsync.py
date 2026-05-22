"""Per-agent vault subset sync.

Each agent owns a list of glob patterns (the manifest). sync_in copies
master-vault files matching those patterns into the agent's working
directory. sync_out copies them back. Files outside the manifest never
move in either direction, which is how v1 enforces per-path ownership.

Why not raw rsync include filters? rsync's include/exclude syntax has
enough corner cases (parent-dir descent rules, `**` semantics across
versions) that we'd be hard to audit. Instead we enumerate matching
files in Python (deterministic, testable), pass them to rsync via
`--files-from=-`, and let rsync handle the actual transfer +
permissions + atomic-replace.

Deletion semantics for v1:
  - sync_in deletes orphans (files in the agent's dir that no longer
    match the manifest OR no longer exist in master). This is what the
    plan calls --delete-excluded.
  - sync_out does NOT delete. If an agent removed a file from its dir,
    we leave master alone. Avoids accidental data loss when an agent
    misbehaves.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .logging_setup import configure as configure_logging
from .logging_setup import get_logger
from .registry import AgentConfig, default_registry_path, load

log = get_logger(__name__)

RSYNC_BIN = os.environ.get("JAF_RSYNC_BIN", "rsync")


class VaultSyncError(Exception):
    pass


@dataclass(frozen=True)
class SyncResult:
    agent: str
    direction: str  # "in" or "out"
    files: int
    deleted: int
    rsync_returncode: int


def default_master_path() -> Path:
    return Path(os.environ.get("JAF_VAULT_MASTER", "./vault-master"))


def _match_files(root: Path, patterns: tuple[str, ...]) -> set[Path]:
    """Return relative paths under `root` of FILES matching any pattern.

    Patterns use Python's pathlib glob syntax (with `**` recursing). Paths
    that resolve outside `root` (defensive against `..` in manifest) are
    discarded.
    """
    if not root.exists():
        return set()
    matched: set[Path] = set()
    root_resolved = root.resolve()
    for pattern in patterns:
        # Path.glob with a leading slash is treated as absolute by pathlib
        # and silently returns nothing; strip leading slashes so manifests
        # are always relative.
        norm = pattern.lstrip("/")
        for hit in root.glob(norm):
            if not hit.is_file():
                continue
            try:
                hit_resolved = hit.resolve()
                hit_resolved.relative_to(root_resolved)
            except ValueError:
                continue  # symlink pointed outside the root; skip
            matched.add(hit.relative_to(root))
    return matched


async def _run_rsync(
    sources_relative: set[Path],
    src_root: Path,
    dst_root: Path,
    *,
    delete_orphans: bool,
) -> tuple[int, int]:
    """Run rsync to transfer the given relative paths from src to dst.

    Returns (rsync_returncode, deleted_count).
    """
    dst_root.mkdir(parents=True, exist_ok=True)
    if not sources_relative and not delete_orphans:
        return 0, 0

    deleted = 0
    if delete_orphans:
        deleted = _prune_orphans(dst_root, sources_relative)

    if not sources_relative:
        return 0, deleted

    files_list = "\n".join(str(p) for p in sorted(sources_relative)) + "\n"
    argv = [
        RSYNC_BIN,
        "-a",
        "--files-from=-",
        f"{src_root}/",
        f"{dst_root}/",
    ]
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout_b, stderr_b = await proc.communicate(files_list.encode("utf-8"))
    if proc.returncode != 0:
        log.error(
            "rsync.failed",
            returncode=proc.returncode,
            stderr=stderr_b.decode("utf-8", errors="replace")[:500],
        )
        raise VaultSyncError(
            f"rsync exited {proc.returncode}: "
            f"{stderr_b.decode('utf-8', errors='replace')[:200]}"
        )
    return proc.returncode, deleted


def _prune_orphans(root: Path, keep_relative: set[Path]) -> int:
    """Remove files under `root` not in keep_relative. Returns count removed."""
    if not root.exists():
        return 0
    keep_resolved = {(root / p).resolve() for p in keep_relative}
    removed = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.resolve() not in keep_resolved:
            try:
                path.unlink()
                removed += 1
            except OSError:
                log.exception("vaultsync.prune_failed", path=str(path))
    # Clean up empty directories left behind.
    for path in sorted(root.rglob("*"), key=lambda p: -len(p.parts)):
        if path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass
    return removed


async def sync_in(agent: AgentConfig, master: Path | None = None) -> SyncResult:
    """Refresh the agent's vault dir from master. Deletes orphans.

    Called at process start (in supervisor.start_initial) and when a new
    agent is hot-added (in supervisor.reload). NEVER called mid-turn —
    we don't want the agent's working set changing during a conversation.
    """
    src = master or default_master_path()
    files = _match_files(src, agent.vault_subset_manifest)
    log.info(
        "vaultsync.sync_in",
        agent=agent.name,
        files=len(files),
        master=str(src),
        dest=str(agent.vault_dir),
    )
    rc, deleted = await _run_rsync(
        files, src, agent.vault_dir, delete_orphans=True
    )
    return SyncResult(
        agent=agent.name, direction="in", files=len(files), deleted=deleted, rsync_returncode=rc
    )


async def sync_out(agent: AgentConfig, master: Path | None = None) -> SyncResult:
    """Propagate agent edits back to master. Per-path-filtered, no deletes.

    Runs from cron every 5 min in the container.
    """
    dst = master or default_master_path()
    # Match against the AGENT's tree — new files added by the agent under
    # one of its owned paths must be picked up. We still filter against the
    # manifest so an agent can't escape its allotted paths even if it
    # writes outside them.
    files = _match_files(agent.vault_dir, agent.vault_subset_manifest)
    log.info(
        "vaultsync.sync_out",
        agent=agent.name,
        files=len(files),
        source=str(agent.vault_dir),
        master=str(dst),
    )
    rc, _ = await _run_rsync(
        files, agent.vault_dir, dst, delete_orphans=False
    )
    return SyncResult(
        agent=agent.name, direction="out", files=len(files), deleted=0, rsync_returncode=rc
    )


# ---------------------------------------------------------------------------
# CLI: invoked from cron (sync_out) or by hand
# ---------------------------------------------------------------------------


async def _cli_run(direction: str, names: list[str]) -> int:
    configure_logging()
    agents = load(default_registry_path())
    if not names:
        targets = agents
    else:
        by_name = {a.name: a for a in agents}
        missing = [n for n in names if n not in by_name]
        if missing:
            print(f"unknown agents: {missing}", file=sys.stderr)
            return 2
        targets = [by_name[n] for n in names]

    rc = 0
    for agent in targets:
        try:
            if direction == "in":
                result = await sync_in(agent)
            else:
                result = await sync_out(agent)
            print(
                f"{result.direction:>3} {result.agent}: {result.files} files"
                f"{f', {result.deleted} orphans removed' if result.deleted else ''}"
            )
        except VaultSyncError as exc:
            print(f"✗ {agent.name}: {exc}", file=sys.stderr)
            rc = 3
    return rc


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m jarvis_agent_factory.vaultsync",
        description="Vault subset sync (rsync wrapper).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    for direction in ("sync_in", "sync_out"):
        sp = sub.add_parser(direction)
        group = sp.add_mutually_exclusive_group()
        group.add_argument("--all", action="store_true", help="all agents (default)")
        group.add_argument(
            "--name", action="append", default=[], help="agent name (repeatable)"
        )
    return p


def cli() -> None:
    args = _build_parser().parse_args()
    direction = "in" if args.cmd == "sync_in" else "out"
    names = args.name if not args.all else []
    sys.exit(asyncio.run(_cli_run(direction, names)))


if __name__ == "__main__":
    cli()
