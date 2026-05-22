"""Tests for Supervisor.reload — the hot-reload diff logic.

We don't spin up real Telegram pollers. We stub `BotPoller.run` to a
no-op (an `asyncio.Event().wait()`) so the supervisor's task lifecycle
machinery exercises real cancellation semantics, but no network is
touched. The token-resolver and getMe are stubbed to always succeed.
"""

from __future__ import annotations

import asyncio
import textwrap
from pathlib import Path

import pytest

from jarvis_agent_factory import ingress as ingress_mod
from jarvis_agent_factory import supervisor as supervisor_mod
from jarvis_agent_factory.dispatcher import Dispatcher
from jarvis_agent_factory.sessions import SessionStore
from jarvis_agent_factory.supervisor import Supervisor


def _write_registry(path: Path, names: list[str]) -> None:
    body = ""
    for n in names:
        body += textwrap.dedent(
            f"""
            [[agent]]
            name = "{n}"
            bot_token_ref = "op://HomeLab/Jarvis-Agent-{n}/token"
            allowed_tools = []
            vault_subset_manifest = []
            chat_id_allowlist = [1]
            """
        )
    path.write_text(body)


class FakeResolver:
    async def resolve(self, uri: str) -> str:
        return f"token-for::{uri}"

    async def close(self) -> None:
        return None


@pytest.fixture
def stub_poller(monkeypatch):
    """Replace BotPoller.run with a long-running no-op task."""

    async def fake_run(self):
        # Block forever (until cancelled). Mimics getUpdates long-poll.
        ev = asyncio.Event()
        await ev.wait()

    monkeypatch.setattr(supervisor_mod.BotPoller, "run", fake_run)

    async def fake_get_me(token, **kwargs):
        return {"username": f"bot_{token[-4:]}", "id": 100}

    monkeypatch.setattr(supervisor_mod, "get_me", fake_get_me)
    monkeypatch.setattr(ingress_mod, "get_me", fake_get_me)


@pytest.mark.asyncio
async def test_reload_adds_new_agent(tmp_path, monkeypatch, stub_poller):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    _write_registry(reg, ["alpha"])

    sessions = SessionStore(tmp_path / "s.db")
    await sessions.open()
    try:
        dispatcher = Dispatcher({}, sessions)
        sup = Supervisor(dispatcher, FakeResolver())

        from jarvis_agent_factory.registry import load
        await sup.start_initial(load(reg))
        assert sup.running_agents == {"alpha"}

        _write_registry(reg, ["alpha", "beta"])
        counts = await sup.reload()
        assert counts == {"added": 1, "removed": 0, "kept": 1}
        assert sup.running_agents == {"alpha", "beta"}
        assert set(dispatcher.get_agents()) == {"alpha", "beta"}

        await sup.shutdown()
    finally:
        await sessions.close()


@pytest.mark.asyncio
async def test_reload_removes_agent(tmp_path, monkeypatch, stub_poller):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    _write_registry(reg, ["alpha", "beta"])

    sessions = SessionStore(tmp_path / "s.db")
    await sessions.open()
    try:
        dispatcher = Dispatcher({}, sessions)
        sup = Supervisor(dispatcher, FakeResolver())

        from jarvis_agent_factory.registry import load
        await sup.start_initial(load(reg))
        assert sup.running_agents == {"alpha", "beta"}

        _write_registry(reg, ["alpha"])
        counts = await sup.reload()
        assert counts == {"added": 0, "removed": 1, "kept": 1}
        assert sup.running_agents == {"alpha"}
        assert set(dispatcher.get_agents()) == {"alpha"}

        await sup.shutdown()
    finally:
        await sessions.close()


@pytest.mark.asyncio
async def test_reload_is_idempotent_when_unchanged(tmp_path, monkeypatch, stub_poller):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    _write_registry(reg, ["alpha", "beta"])

    sessions = SessionStore(tmp_path / "s.db")
    await sessions.open()
    try:
        dispatcher = Dispatcher({}, sessions)
        sup = Supervisor(dispatcher, FakeResolver())
        from jarvis_agent_factory.registry import load
        await sup.start_initial(load(reg))

        counts = await sup.reload()
        assert counts == {"added": 0, "removed": 0, "kept": 2}
        assert sup.running_agents == {"alpha", "beta"}

        await sup.shutdown()
    finally:
        await sessions.close()


@pytest.mark.asyncio
async def test_reload_with_invalid_registry_does_not_clobber(
    tmp_path, monkeypatch, stub_poller
):
    monkeypatch.setenv("JAF_AGENTS_DIR", str(tmp_path / "agents"))
    reg = tmp_path / "agents.toml"
    monkeypatch.setenv("JAF_REGISTRY_PATH", str(reg))
    _write_registry(reg, ["alpha"])

    sessions = SessionStore(tmp_path / "s.db")
    await sessions.open()
    try:
        dispatcher = Dispatcher({}, sessions)
        sup = Supervisor(dispatcher, FakeResolver())
        from jarvis_agent_factory.registry import load
        await sup.start_initial(load(reg))

        # Corrupt the registry.
        reg.write_text("this is not valid TOML [[[")
        counts = await sup.reload()
        assert counts.get("error") == 1
        # Existing agent must still be running.
        assert sup.running_agents == {"alpha"}

        await sup.shutdown()
    finally:
        await sessions.close()
