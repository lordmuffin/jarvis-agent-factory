"""Telegram getUpdates long-poll loop + sendMessage helper.

One BotPoller per bot token. Telegram allows only one consumer per token,
so this is the only place we hit getUpdates for a given bot.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from .logging_setup import get_logger

log = get_logger(__name__)

TELEGRAM_API = "https://api.telegram.org"
LONG_POLL_TIMEOUT = 25  # seconds; getUpdates blocks server-side
NETWORK_TIMEOUT = 35  # seconds; client timeout > server timeout


@dataclass(frozen=True)
class IncomingMessage:
    bot_id: str  # the agent name, NOT the bot token
    chat_id: int
    text: str
    message_id: int
    update_id: int


MessageHandler = Callable[[IncomingMessage], Awaitable[None]]


class TelegramAPIError(Exception):
    pass


async def send_message(
    bot_token: str,
    chat_id: int,
    text: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> int:
    """Send a message, return its message_id. Raises TelegramAPIError on failure."""
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=15.0)
    try:
        r = await client.post(
            f"{TELEGRAM_API}/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
        )
        if r.status_code != 200:
            raise TelegramAPIError(
                f"sendMessage HTTP {r.status_code}: {r.text[:200]}"
            )
        payload = r.json()
        if not payload.get("ok"):
            raise TelegramAPIError(f"sendMessage not ok: {payload!r}")
        return int(payload["result"]["message_id"])
    finally:
        if owns_client:
            await client.aclose()


async def get_me(bot_token: str, *, client: httpx.AsyncClient | None = None) -> dict:
    """Validate a token by calling getMe. Raises TelegramAPIError on failure."""
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=10.0)
    try:
        r = await client.get(f"{TELEGRAM_API}/bot{bot_token}/getMe")
        if r.status_code != 200:
            raise TelegramAPIError(f"getMe HTTP {r.status_code}: {r.text[:200]}")
        payload = r.json()
        if not payload.get("ok"):
            raise TelegramAPIError(f"getMe not ok: {payload!r}")
        return payload["result"]
    finally:
        if owns_client:
            await client.aclose()


class BotPoller:
    """Long-polls getUpdates for one bot, dispatches each text message."""

    def __init__(self, bot_id: str, bot_token: str, handler: MessageHandler) -> None:
        self.bot_id = bot_id
        self._token = bot_token
        self._handler = handler
        self._offset: int = 0
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        log.info("ingress.start", bot_id=self.bot_id)
        async with httpx.AsyncClient(timeout=NETWORK_TIMEOUT) as client:
            while not self._stop.is_set():
                try:
                    updates = await self._get_updates(client)
                except (httpx.TransportError, httpx.TimeoutException) as exc:
                    log.warning("ingress.transport", bot_id=self.bot_id, err=str(exc))
                    await asyncio.sleep(2)
                    continue
                except TelegramAPIError as exc:
                    log.error("ingress.api_error", bot_id=self.bot_id, err=str(exc))
                    await asyncio.sleep(5)
                    continue

                for upd in updates:
                    try:
                        await self._dispatch(upd)
                    except Exception:
                        log.exception("ingress.handler_failed", bot_id=self.bot_id)
                    # Always advance past this update so we don't loop on a
                    # message the handler can't process.
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
        log.info("ingress.stop", bot_id=self.bot_id)

    async def _get_updates(self, client: httpx.AsyncClient) -> list[dict]:
        params: dict[str, object] = {
            "timeout": LONG_POLL_TIMEOUT,
            "allowed_updates": '["message"]',
        }
        if self._offset:
            params["offset"] = self._offset
        r = await client.get(
            f"{TELEGRAM_API}/bot{self._token}/getUpdates",
            params=params,
            timeout=NETWORK_TIMEOUT,
        )
        if r.status_code != 200:
            raise TelegramAPIError(f"getUpdates HTTP {r.status_code}: {r.text[:200]}")
        payload = r.json()
        if not payload.get("ok"):
            raise TelegramAPIError(f"getUpdates not ok: {payload!r}")
        return payload.get("result") or []

    async def _dispatch(self, upd: dict) -> None:
        msg = upd.get("message")
        if not msg:
            return
        text = msg.get("text")
        if not isinstance(text, str) or not text:
            # ignore stickers, photos, edits etc for the thin slice
            return
        await self._handler(
            IncomingMessage(
                bot_id=self.bot_id,
                chat_id=int(msg["chat"]["id"]),
                text=text,
                message_id=int(msg["message_id"]),
                update_id=int(upd["update_id"]),
            )
        )
