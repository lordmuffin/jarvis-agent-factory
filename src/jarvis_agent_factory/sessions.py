"""SQLite-backed session_id store keyed by (bot_id, chat_id).

Stores the most recent Claude Code session_id for each (bot, chat) pair so
that follow-up turns can `claude --resume <id>` and pick up where the
previous turn left off, even across process restarts.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import aiosqlite

__all__ = ["SessionStore"]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    bot_id      TEXT NOT NULL,
    chat_id     INTEGER NOT NULL,
    session_id  TEXT NOT NULL,
    updated_at  REAL NOT NULL,
    PRIMARY KEY (bot_id, chat_id)
);
"""


def _default_db_path() -> Path:
    data_dir = Path(os.environ.get("JAF_DATA_DIR", "./state"))
    return data_dir / "sessions.db"


class SessionStore:
    """Async sqlite wrapper.

    Open once at startup with `await store.open()`, close with `await store.close()`.
    """

    def __init__(self, db_path: Path | None = None) -> None:
        self._path = db_path or _default_db_path()
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self._path)
        await self._db.executescript(_SCHEMA)
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def get(self, bot_id: str, chat_id: int) -> str | None:
        assert self._db is not None, "SessionStore not opened"
        async with self._db.execute(
            "SELECT session_id FROM sessions WHERE bot_id = ? AND chat_id = ?",
            (bot_id, chat_id),
        ) as cur:
            row = await cur.fetchone()
        return row[0] if row else None

    async def set(self, bot_id: str, chat_id: int, session_id: str) -> None:
        assert self._db is not None, "SessionStore not opened"
        await self._db.execute(
            """
            INSERT INTO sessions (bot_id, chat_id, session_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(bot_id, chat_id) DO UPDATE SET
                session_id = excluded.session_id,
                updated_at = excluded.updated_at
            """,
            (bot_id, chat_id, session_id, time.time()),
        )
        await self._db.commit()

    async def clear(self, bot_id: str, chat_id: int) -> None:
        assert self._db is not None, "SessionStore not opened"
        await self._db.execute(
            "DELETE FROM sessions WHERE bot_id = ? AND chat_id = ?",
            (bot_id, chat_id),
        )
        await self._db.commit()
