from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jarvis_agent_factory import registry


def _write_registry(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "agents.toml"
    p.write_text(textwrap.dedent(body))
    return p


def test_load_valid_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    p = _write_registry(
        tmp_path,
        """
        [[agent]]
        name = "scheduler"
        bot_token_ref = "op://HomeLab/Jarvis-Agent-Scheduler/token"
        allowed_tools = ["Read", "Edit"]
        vault_subset_manifest = ["10 Projects/Schedule/**"]
        chat_id_allowlist = [12345]
        """,
    )
    agents = registry.load(p)
    assert len(agents) == 1
    a = agents[0]
    assert a.name == "scheduler"
    assert a.bot_token_ref.startswith("op://")
    assert a.allowed_tools == ("Read", "Edit")
    assert a.chat_id_allowlist == frozenset({12345})
    assert a.vault_dir == Path(tmp_path / "agents" / "scheduler" / "vault")


def test_rejects_non_op_token_ref(tmp_path, monkeypatch):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    p = _write_registry(
        tmp_path,
        """
        [[agent]]
        name = "bad"
        bot_token_ref = "literal-token-leaked"
        """,
    )
    with pytest.raises(ValueError, match="op://"):
        registry.load(p)


def test_rejects_duplicate_names(tmp_path, monkeypatch):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    p = _write_registry(
        tmp_path,
        """
        [[agent]]
        name = "dup"
        bot_token_ref = "op://x/y/z"

        [[agent]]
        name = "dup"
        bot_token_ref = "op://x/y/z"
        """,
    )
    with pytest.raises(ValueError, match="duplicate"):
        registry.load(p)


def test_rejects_wrong_types(tmp_path, monkeypatch):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    p = _write_registry(
        tmp_path,
        """
        [[agent]]
        name = "bad"
        bot_token_ref = "op://x/y/z"
        chat_id_allowlist = ["not-an-int"]
        """,
    )
    with pytest.raises(ValueError, match="chat_id_allowlist"):
        registry.load(p)
