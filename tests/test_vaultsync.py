"""End-to-end tests for vaultsync.

These actually invoke /usr/bin/rsync against tmp dirs. The cost is a few
hundred ms per test; the benefit is we exercise the real `--files-from`
path including parent-dir creation and the pruning step.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from jarvis_agent_factory import vaultsync
from jarvis_agent_factory.registry import AgentConfig

# Skip the file when rsync isn't on PATH (CI containers without it).
pytestmark = pytest.mark.skipif(
    shutil.which("rsync") is None, reason="rsync not available"
)


def _agent(name: str, vault_dir: Path, manifest: tuple[str, ...]) -> AgentConfig:
    return AgentConfig(
        name=name,
        bot_token_ref="op://X/Y/Z",
        system_prompt_path=None,
        allowed_tools=(),
        vault_subset_manifest=manifest,
        chat_id_allowlist=frozenset(),
        vault_dir=vault_dir,
    )


def _populate_master(master: Path) -> None:
    (master / "10 Projects" / "Schedule" / "sub").mkdir(parents=True)
    (master / "10 Projects" / "Schedule" / "week.md").write_text("week content")
    (master / "10 Projects" / "Schedule" / "sub" / "nested.md").write_text("nested")
    (master / "10 Projects" / "Other").mkdir()
    (master / "10 Projects" / "Other" / "private.md").write_text("not yours")
    (master / "30 Resources").mkdir()
    (master / "30 Resources" / "ref.md").write_text("reference")


# ---------------------------------------------------------------------------
# _match_files
# ---------------------------------------------------------------------------


def test_match_files_returns_files_under_glob(tmp_path):
    _populate_master(tmp_path)
    got = vaultsync._match_files(tmp_path, ("10 Projects/Schedule/**",))
    assert got == {
        Path("10 Projects/Schedule/week.md"),
        Path("10 Projects/Schedule/sub/nested.md"),
    }


def test_match_files_combines_multiple_patterns(tmp_path):
    _populate_master(tmp_path)
    got = vaultsync._match_files(
        tmp_path,
        ("10 Projects/Schedule/**", "30 Resources/*.md"),
    )
    assert Path("10 Projects/Schedule/week.md") in got
    assert Path("30 Resources/ref.md") in got
    # Sibling dirs not in any manifest entry stay out.
    assert Path("10 Projects/Other/private.md") not in got


def test_match_files_missing_root(tmp_path):
    assert vaultsync._match_files(tmp_path / "does-not-exist", ("**",)) == set()


# ---------------------------------------------------------------------------
# sync_in
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_in_copies_matching_files_only(tmp_path):
    master = tmp_path / "master"
    master.mkdir()
    _populate_master(master)
    vault = tmp_path / "agent" / "vault"

    agent = _agent("scheduler", vault, ("10 Projects/Schedule/**",))
    result = await vaultsync.sync_in(agent, master)

    assert result.rsync_returncode == 0
    assert result.files == 2
    assert (vault / "10 Projects" / "Schedule" / "week.md").read_text() == "week content"
    assert (vault / "10 Projects" / "Schedule" / "sub" / "nested.md").read_text() == "nested"
    # Private path NOT propagated.
    assert not (vault / "10 Projects" / "Other" / "private.md").exists()
    # 30 Resources NOT propagated.
    assert not (vault / "30 Resources").exists()


@pytest.mark.asyncio
async def test_sync_in_prunes_orphans(tmp_path):
    master = tmp_path / "master"
    master.mkdir()
    _populate_master(master)
    vault = tmp_path / "agent" / "vault"
    vault.mkdir(parents=True)

    # Pre-seed agent's dir with a stale file that's no longer in the manifest.
    stale = vault / "10 Projects" / "Schedule" / "stale.md"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("stale!")
    other_stale = vault / "unrelated.md"
    other_stale.write_text("also stale")

    agent = _agent("scheduler", vault, ("10 Projects/Schedule/**",))
    result = await vaultsync.sync_in(agent, master)

    assert result.deleted >= 1
    assert not stale.exists()
    assert not other_stale.exists()
    # Fresh files still arrived.
    assert (vault / "10 Projects" / "Schedule" / "week.md").exists()


# ---------------------------------------------------------------------------
# sync_out
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_out_writes_back_only_owned_paths(tmp_path):
    master = tmp_path / "master"
    master.mkdir()
    _populate_master(master)
    vault = tmp_path / "agent" / "vault"
    vault.mkdir(parents=True)

    # Agent edits a file inside its manifest...
    (vault / "10 Projects" / "Schedule").mkdir(parents=True)
    (vault / "10 Projects" / "Schedule" / "week.md").write_text("edited by agent")
    # ...and (somehow) writes a file OUTSIDE its manifest.
    (vault / "secrets.md").write_text("sneaky")

    agent = _agent("scheduler", vault, ("10 Projects/Schedule/**",))
    result = await vaultsync.sync_out(agent, master)
    assert result.rsync_returncode == 0

    # Owned path propagated.
    assert (master / "10 Projects" / "Schedule" / "week.md").read_text() == "edited by agent"
    # Out-of-manifest file did NOT touch master.
    assert not (master / "secrets.md").exists()


@pytest.mark.asyncio
async def test_sync_out_does_not_delete_master_files(tmp_path):
    master = tmp_path / "master"
    master.mkdir()
    _populate_master(master)
    vault = tmp_path / "agent" / "vault"
    vault.mkdir(parents=True)

    # Agent removed `week.md` from its dir (the file just isn't there).
    # sync_out must NOT delete it from master.
    agent = _agent("scheduler", vault, ("10 Projects/Schedule/**",))
    await vaultsync.sync_out(agent, master)
    assert (master / "10 Projects" / "Schedule" / "week.md").exists()
