"""Routing layer between ingress (Telegram) and runtime (claude -p).

Responsibilities:
  - enforce per-agent chat_id_allowlist;
  - serialize concurrent turns within a single (bot, chat) — Claude Code
    sessions are not safe to interleave, so messages from the same chat
    queue up;
  - cap global concurrent subprocesses via an asyncio.Semaphore;
  - schedule a "still working…" interim Telegram message at ~10s so users
    know something is happening when claude takes a while;
  - persist the new session_id on every successful turn.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass

from .ingress import IncomingMessage, send_message
from .logging_setup import bind, clear, get_logger
from .registry import AgentConfig
from .runtime import RuntimeError_, run_turn
from .sessions import SessionStore

log = get_logger(__name__)

INTERIM_DELAY_SECONDS = 10
DEFAULT_GLOBAL_CONCURRENCY = 3


@dataclass(frozen=True)
class AgentBundle:
    """Everything the dispatcher needs to handle one agent's incoming messages."""

    config: AgentConfig
    bot_token: str  # resolved from bot_token_ref


class Dispatcher:
    def __init__(
        self,
        agents: dict[str, AgentBundle],
        sessions: SessionStore,
        *,
        oauth_token: str | None = None,
        global_concurrency: int = DEFAULT_GLOBAL_CONCURRENCY,
    ) -> None:
        self._agents = agents
        self._sessions = sessions
        self._oauth_token = oauth_token
        self._slots = asyncio.Semaphore(global_concurrency)
        self._chat_queues: dict[tuple[str, int], asyncio.Queue[IncomingMessage]] = {}
        self._chat_workers: dict[tuple[str, int], asyncio.Task[None]] = {}

    def get_agents(self) -> dict[str, AgentBundle]:
        return self._agents

    def register_agent(self, bundle: AgentBundle) -> None:
        """Add or replace an agent. Safe to call at runtime (hot reload)."""
        self._agents[bundle.config.name] = bundle

    def unregister_agent(self, name: str) -> AgentBundle | None:
        """Remove an agent and tear down its per-chat workers.

        In-flight turns running under the old bundle are cancelled. The
        SessionStore rows are NOT deleted; if the agent is later re-added
        with the same name, conversations resume from where they left off.
        """
        bundle = self._agents.pop(name, None)
        # Cancel any per-chat worker bound to this agent.
        for key in list(self._chat_workers):
            if key[0] == name:
                task = self._chat_workers.pop(key)
                task.cancel()
                self._chat_queues.pop(key, None)
        return bundle

    async def shutdown(self) -> None:
        for task in self._chat_workers.values():
            task.cancel()
        for task in self._chat_workers.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def handle(self, msg: IncomingMessage) -> None:
        """Entrypoint called by ingress for every inbound text message."""
        agent_bundle = self._agents.get(msg.bot_id)
        if agent_bundle is None:
            log.warning("dispatch.unknown_agent", bot_id=msg.bot_id)
            return
        if msg.chat_id not in agent_bundle.config.chat_id_allowlist:
            log.warning(
                "dispatch.allowlist_block",
                bot_id=msg.bot_id,
                chat_id=msg.chat_id,
            )
            return

        key = (msg.bot_id, msg.chat_id)
        queue = self._chat_queues.get(key)
        if queue is None:
            queue = asyncio.Queue()
            self._chat_queues[key] = queue
            self._chat_workers[key] = asyncio.create_task(
                self._chat_worker(key, queue, agent_bundle),
                name=f"chat-worker-{msg.bot_id}-{msg.chat_id}",
            )
        await queue.put(msg)

    async def _chat_worker(
        self,
        key: tuple[str, int],
        queue: asyncio.Queue[IncomingMessage],
        bundle: AgentBundle,
    ) -> None:
        bot_id, chat_id = key
        try:
            while True:
                msg = await queue.get()
                bind(bot_id=bot_id, chat_id=chat_id, agent_name=bundle.config.name)
                try:
                    await self._handle_one(msg, bundle)
                except Exception:
                    log.exception("dispatch.turn_failed")
                    # best-effort user-facing error
                    try:
                        await send_message(
                            bundle.bot_token,
                            chat_id,
                            "⚠️ Something went wrong handling that message. Check logs.",
                        )
                    except Exception:
                        log.exception("dispatch.error_reply_failed")
                finally:
                    clear()
                    queue.task_done()
        except asyncio.CancelledError:
            return

    async def _handle_one(self, msg: IncomingMessage, bundle: AgentBundle) -> None:
        prior_session = await self._sessions.get(msg.bot_id, msg.chat_id)

        interim_task = asyncio.create_task(
            self._send_interim_after(bundle.bot_token, msg.chat_id, INTERIM_DELAY_SECONDS)
        )
        try:
            async with self._slots:
                try:
                    result = await run_turn(
                        bundle.config.runtime_config(),
                        msg.text,
                        prior_session,
                        oauth_token=self._oauth_token,
                    )
                except RuntimeError_ as exc:
                    log.error("dispatch.runtime_error", err=str(exc))
                    await send_message(
                        bundle.bot_token,
                        msg.chat_id,
                        f"⚠️ Runtime error: {exc}",
                    )
                    return
        finally:
            interim_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await interim_task

        await self._sessions.set(msg.bot_id, msg.chat_id, result.session_id)
        await send_message(bundle.bot_token, msg.chat_id, result.reply)

    async def _send_interim_after(self, bot_token: str, chat_id: int, delay: int) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        try:
            await send_message(bot_token, chat_id, "⏳ still working…")
        except Exception:
            log.exception("dispatch.interim_failed")


