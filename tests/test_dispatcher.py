"""Dispatcher tests with fakes for runtime + telegram send.

Verifies:
  - allowlist gates an out-of-list chat;
  - on-success path persists the new session_id and sends the reply;
  - turns within one (bot, chat) are serialized;
  - interim "working…" message is suppressed when reply lands quickly.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jarvis_agent_factory import dispatcher as dispatcher_mod
from jarvis_agent_factory.dispatcher import AgentBundle, Dispatcher
from jarvis_agent_factory.ingress import IncomingMessage
from jarvis_agent_factory.registry import AgentConfig
from jarvis_agent_factory.runtime import TurnResult
from jarvis_agent_factory.sessions import SessionStore


def _mk_agent(name: str, allowlist: list[int]) -> AgentConfig:
    return AgentConfig(
        name=name,
        bot_token_ref="op://X/Y/Z",
        system_prompt_path=None,
        allowed_tools=(),
        vault_subset_manifest=(),
        chat_id_allowlist=frozenset(allowlist),
        vault_dir=Path("/tmp/jaf-test-vault"),
    )


class FakeRuntime:
    def __init__(self):
        self.calls: list[tuple[str, str | None]] = []

    async def run_turn(self, agent, text, session_id, *, oauth_token=None):
        self.calls.append((text, session_id))
        await asyncio.sleep(0)  # yield once
        return TurnResult(reply=f"reply:{text}", session_id=f"sess-{len(self.calls)}")


class FakeTelegram:
    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, bot_token, chat_id, text, *, client=None):
        self.sent.append((chat_id, text))
        return 1


@pytest.mark.asyncio
async def test_allowlist_blocks_non_allowed_chat(tmp_path, monkeypatch):
    fake_rt = FakeRuntime()
    fake_tg = FakeTelegram()
    monkeypatch.setattr(dispatcher_mod, "run_turn", fake_rt.run_turn)
    monkeypatch.setattr(dispatcher_mod, "send_message", fake_tg.send_message)

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        agent = _mk_agent("scheduler", allowlist=[111])
        d = Dispatcher(
            {"scheduler": AgentBundle(config=agent, bot_token="t")},
            store,
        )
        await d.handle(
            IncomingMessage(
                bot_id="scheduler", chat_id=999, text="hi", message_id=1, update_id=1
            )
        )
        # Give event loop a tick to process; no chat worker should spin up.
        await asyncio.sleep(0.05)
        assert fake_rt.calls == []
        assert fake_tg.sent == []
        await d.shutdown()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_happy_path_persists_session_and_sends_reply(tmp_path, monkeypatch):
    fake_rt = FakeRuntime()
    fake_tg = FakeTelegram()
    monkeypatch.setattr(dispatcher_mod, "run_turn", fake_rt.run_turn)
    monkeypatch.setattr(dispatcher_mod, "send_message", fake_tg.send_message)

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        agent = _mk_agent("scheduler", allowlist=[111])
        d = Dispatcher(
            {"scheduler": AgentBundle(config=agent, bot_token="t")},
            store,
        )
        await d.handle(
            IncomingMessage(
                bot_id="scheduler", chat_id=111, text="hello", message_id=1, update_id=1
            )
        )
        # Wait for the worker to drain.
        for _ in range(50):
            if fake_tg.sent:
                break
            await asyncio.sleep(0.02)

        assert fake_rt.calls == [("hello", None)]
        assert fake_tg.sent == [(111, "reply:hello")]
        assert await store.get("scheduler", 111) == "sess-1"
        await d.shutdown()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_serializes_within_one_chat(tmp_path, monkeypatch):
    fake_rt = FakeRuntime()
    fake_tg = FakeTelegram()
    monkeypatch.setattr(dispatcher_mod, "run_turn", fake_rt.run_turn)
    monkeypatch.setattr(dispatcher_mod, "send_message", fake_tg.send_message)

    store = SessionStore(tmp_path / "s.db")
    await store.open()
    try:
        agent = _mk_agent("scheduler", allowlist=[111])
        d = Dispatcher(
            {"scheduler": AgentBundle(config=agent, bot_token="t")},
            store,
        )
        for i, text in enumerate(("one", "two", "three"), start=1):
            await d.handle(
                IncomingMessage(
                    bot_id="scheduler",
                    chat_id=111,
                    text=text,
                    message_id=i,
                    update_id=i,
                )
            )
        for _ in range(100):
            if len(fake_tg.sent) == 3:
                break
            await asyncio.sleep(0.02)

        # Each turn sees the previous turn's session_id (proves serialization +
        # resume wiring).
        assert fake_rt.calls == [
            ("one", None),
            ("two", "sess-1"),
            ("three", "sess-2"),
        ]
        assert [t for _, t in fake_tg.sent] == ["reply:one", "reply:two", "reply:three"]
        await d.shutdown()
    finally:
        await store.close()
