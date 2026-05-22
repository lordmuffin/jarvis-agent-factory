"""Tests for the operator-facing factory CLI.

The interactive `cmd_create` path involves network (Telegram + 1Password
Connect) and stdin prompts. We test it by monkeypatching the interview
helpers and the network adapters — the test exercises real argv handling,
real agents.toml writing, and the SecretResolver passthrough path.
"""

from __future__ import annotations

import argparse
import signal
import textwrap

import pytest

from jarvis_agent_factory import factory, pidfile
from jarvis_agent_factory.factory import _AgentDraft, _append_registry_row


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


def test_append_registry_row_creates_file(tmp_path):
    reg = tmp_path / "agents.toml"
    draft = _AgentDraft(
        name="scheduler",
        purpose="weekly scheduling",
        vault_paths=["10 Projects/Schedule/**"],
        chat_id_allowlist=[12345],
        allowed_tools=["Read", "Edit"],
    )
    _append_registry_row(
        reg, draft, "op://HomeLab/Jarvis-Agent-scheduler/token", "system_prompts/scheduler.md"
    )

    body = reg.read_text()
    assert "[[agent]]" in body
    assert 'name = "scheduler"' in body
    assert 'bot_token_ref = "op://HomeLab/Jarvis-Agent-scheduler/token"' in body
    assert '"Read"' in body and '"Edit"' in body
    assert '"10 Projects/Schedule/**"' in body
    assert "12345" in body


def test_append_registry_row_appends_not_replaces(tmp_path):
    reg = tmp_path / "agents.toml"
    reg.write_text(
        textwrap.dedent(
            """
            [[agent]]
            name = "first"
            bot_token_ref = "op://HomeLab/Jarvis-Agent-first/token"
            chat_id_allowlist = [1]
            allowed_tools = []
            vault_subset_manifest = []
            """
        )
    )
    _append_registry_row(
        reg,
        _AgentDraft(
            name="second",
            purpose="",
            vault_paths=[],
            chat_id_allowlist=[2],
            allowed_tools=[],
        ),
        "op://HomeLab/Jarvis-Agent-second/token",
        "system_prompts/second.md",
    )
    body = reg.read_text()
    assert 'name = "first"' in body
    assert 'name = "second"' in body


# ---------------------------------------------------------------------------
# `factory list`
# ---------------------------------------------------------------------------


def test_cmd_list_no_registry(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(tmp_path / "agents.toml"))
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    rc = factory.cmd_list(argparse.Namespace())
    assert rc == 0
    out = capsys.readouterr().out
    assert "no registry" in out


def test_cmd_list_with_agents(tmp_path, monkeypatch, capsys):
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    _append_registry_row(
        reg,
        _AgentDraft(
            name="scheduler",
            purpose="",
            vault_paths=["**"],
            chat_id_allowlist=[42],
            allowed_tools=["Read"],
        ),
        "op://HomeLab/Jarvis-Agent-scheduler/token",
        "system_prompts/scheduler.md",
    )
    rc = factory.cmd_list(argparse.Namespace())
    assert rc == 0
    out = capsys.readouterr().out
    assert "scheduler" in out
    assert "op://HomeLab/Jarvis-Agent-scheduler/token" in out
    assert "42" in out


# ---------------------------------------------------------------------------
# `factory reload`
# ---------------------------------------------------------------------------


def test_cmd_reload_no_pidfile(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    rc = factory.cmd_reload(argparse.Namespace())
    assert rc == 4
    err = capsys.readouterr().err
    assert "no pidfile" in err


def test_cmd_reload_sends_sighup(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    received: list[int] = []

    def fake_kill(pid: int, sig: int) -> None:
        received.append(sig)

    # Write a pidfile pointing at our own PID (so is_running() returns True).
    pidfile.write()
    # Patch only the os.kill call inside factory; pidfile.is_running uses its
    # own os.kill(pid, 0) which we leave alone (it succeeds against our PID).
    monkeypatch.setattr(factory.os, "kill", fake_kill)
    rc = factory.cmd_reload(argparse.Namespace())
    assert rc == 0
    assert signal.SIGHUP in received


def test_cmd_reload_stale_pidfile(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    # Pick a PID extremely unlikely to be running.
    pidfile_path = pidfile.default_path()
    pidfile_path.parent.mkdir(parents=True, exist_ok=True)
    pidfile_path.write_text("9999999")

    rc = factory.cmd_reload(argparse.Namespace())
    assert rc == 4
    assert not pidfile_path.exists()  # should have been cleaned up
    err = capsys.readouterr().err
    assert "not running" in err


# ---------------------------------------------------------------------------
# `factory create` (full happy path, all network mocked)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cmd_create_happy_path(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    monkeypatch.setenv("JAF_SECRET_PASSTHROUGH", "1")
    monkeypatch.setenv("JAF_SECRET_OVERRIDES", "{}")

    # Stub the interview + token prompt.
    draft = _AgentDraft(
        name="scheduler",
        purpose="run my weeks",
        vault_paths=["10 Projects/Schedule/**"],
        chat_id_allowlist=[12345],
        allowed_tools=["Read", "Edit"],
    )
    monkeypatch.setattr(factory, "_interview", lambda: draft)

    inputs = iter(["bot-token-XYZ"])
    monkeypatch.setattr("builtins.input", lambda *a, **kw: next(inputs))

    async def fake_get_me(token, *, client=None):
        return {"username": "scheduler_bot", "id": 999}

    monkeypatch.setattr(factory, "get_me", fake_get_me)

    # Reload is a no-op without a running dispatcher; just stub it.
    monkeypatch.setattr(factory, "cmd_reload", lambda *a, **kw: 0)

    rc = await factory.cmd_create(argparse.Namespace())
    assert rc == 0
    body = reg.read_text()
    assert 'name = "scheduler"' in body
    assert (
        'bot_token_ref = "op://HomeLab/Jarvis-Agent-scheduler/token"' in body
    )

    prompt_file = tmp_path / "state" / "system_prompts" / "scheduler.md"
    assert prompt_file.exists()
    assert "Agent: scheduler" in prompt_file.read_text()


@pytest.mark.asyncio
async def test_cmd_create_rejects_duplicate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    monkeypatch.setenv("JAF_SECRET_PASSTHROUGH", "1")
    monkeypatch.setenv("JAF_SECRET_OVERRIDES", "{}")

    _append_registry_row(
        reg,
        _AgentDraft(
            name="scheduler",
            purpose="",
            vault_paths=[],
            chat_id_allowlist=[1],
            allowed_tools=[],
        ),
        "op://HomeLab/Jarvis-Agent-scheduler/token",
        "system_prompts/scheduler.md",
    )

    draft = _AgentDraft(
        name="scheduler",  # collision
        purpose="",
        vault_paths=[],
        chat_id_allowlist=[2],
        allowed_tools=[],
    )
    monkeypatch.setattr(factory, "_interview", lambda: draft)

    rc = await factory.cmd_create(argparse.Namespace())
    assert rc == 2
    err = capsys.readouterr().err
    assert "already exists" in err


@pytest.mark.asyncio
async def test_cmd_create_rejects_manifest_overlap(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("JAF_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    monkeypatch.setenv("JAF_SECRET_PASSTHROUGH", "1")
    monkeypatch.setenv("JAF_SECRET_OVERRIDES", "{}")

    _append_registry_row(
        reg,
        _AgentDraft(
            name="alpha",
            purpose="",
            vault_paths=["shared/**"],
            chat_id_allowlist=[1],
            allowed_tools=[],
        ),
        "op://HomeLab/Jarvis-Agent-alpha/token",
        "system_prompts/alpha.md",
    )

    draft = _AgentDraft(
        name="beta",
        purpose="",
        vault_paths=["shared/**"],  # overlaps alpha
        chat_id_allowlist=[2],
        allowed_tools=[],
    )
    monkeypatch.setattr(factory, "_interview", lambda: draft)

    rc = await factory.cmd_create(argparse.Namespace())
    assert rc == 2
    err = capsys.readouterr().err
    assert "overlap" in err
