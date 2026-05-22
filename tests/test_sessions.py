from __future__ import annotations

import pytest

from jarvis_agent_factory.sessions import SessionStore


@pytest.mark.asyncio
async def test_set_get_roundtrip(tmp_path):
    store = SessionStore(tmp_path / "sessions.db")
    await store.open()
    try:
        assert await store.get("scheduler", 1) is None
        await store.set("scheduler", 1, "sess-abc")
        assert await store.get("scheduler", 1) == "sess-abc"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_upsert_overrides(tmp_path):
    store = SessionStore(tmp_path / "sessions.db")
    await store.open()
    try:
        await store.set("scheduler", 1, "sess-1")
        await store.set("scheduler", 1, "sess-2")
        assert await store.get("scheduler", 1) == "sess-2"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_isolated_by_bot_and_chat(tmp_path):
    store = SessionStore(tmp_path / "sessions.db")
    await store.open()
    try:
        await store.set("a", 1, "sa1")
        await store.set("a", 2, "sa2")
        await store.set("b", 1, "sb1")
        assert await store.get("a", 1) == "sa1"
        assert await store.get("a", 2) == "sa2"
        assert await store.get("b", 1) == "sb1"
        assert await store.get("b", 2) is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_persists_across_reopen(tmp_path):
    db = tmp_path / "sessions.db"
    store = SessionStore(db)
    await store.open()
    await store.set("scheduler", 42, "persisted")
    await store.close()

    store2 = SessionStore(db)
    await store2.open()
    try:
        assert await store2.get("scheduler", 42) == "persisted"
    finally:
        await store2.close()
