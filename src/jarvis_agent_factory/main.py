"""Entrypoint: load registry → resolve secrets → start one poller per agent.

Wires every Phase A module together. Hot reload (SIGHUP) is wired in but the
implementation is a Phase B concern; for the thin slice SIGHUP just logs.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys

from .dispatcher import AgentBundle, Dispatcher
from .ingress import BotPoller, get_me
from .logging_setup import configure as configure_logging
from .logging_setup import get_logger
from .registry import AgentConfig, default_registry_path, load
from .secrets import SecretResolver
from .sessions import SessionStore

log = get_logger(__name__)


async def _resolve_bundles(
    agents: list[AgentConfig], resolver: SecretResolver
) -> dict[str, AgentBundle]:
    """Resolve every agent's bot token. Validates each via getMe."""
    bundles: dict[str, AgentBundle] = {}
    for agent in agents:
        try:
            token = await resolver.resolve(agent.bot_token_ref)
        except Exception:
            log.exception("startup.token_resolve_failed", agent=agent.name)
            continue
        try:
            me = await get_me(token)
        except Exception:
            log.exception("startup.token_invalid", agent=agent.name)
            continue
        log.info(
            "startup.agent_ready",
            agent=agent.name,
            telegram_username=me.get("username"),
            telegram_id=me.get("id"),
        )
        bundles[agent.name] = AgentBundle(config=agent, bot_token=token)
    return bundles


async def run() -> int:
    configure_logging()
    log.info("startup.begin", pid=os.getpid())

    oauth_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if not oauth_token:
        log.error("startup.no_oauth_token")
        return 2

    registry_path = default_registry_path()
    try:
        agents = load(registry_path)
    except FileNotFoundError:
        log.error("startup.no_registry", path=str(registry_path))
        return 2
    except Exception:
        log.exception("startup.registry_invalid", path=str(registry_path))
        return 2
    log.info("startup.registry_loaded", count=len(agents))

    sessions = SessionStore()
    await sessions.open()

    resolver = SecretResolver()
    bundles = await _resolve_bundles(agents, resolver)
    if not bundles:
        log.error("startup.no_runnable_agents")
        await sessions.close()
        await resolver.close()
        return 2

    dispatcher = Dispatcher(bundles, sessions, oauth_token=oauth_token)

    pollers: list[BotPoller] = []
    poll_tasks: list[asyncio.Task[None]] = []
    for name, bundle in bundles.items():
        poller = BotPoller(
            bot_id=name,
            bot_token=bundle.bot_token,
            handler=dispatcher.handle,
        )
        pollers.append(poller)
        poll_tasks.append(asyncio.create_task(poller.run(), name=f"poll-{name}"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _stop(*_: object) -> None:
        log.info("shutdown.signal_received")
        stop.set()

    def _reload(*_: object) -> None:
        log.info("reload.signal_received_noop", note="hot reload is Phase B")

    loop.add_signal_handler(signal.SIGTERM, _stop)
    loop.add_signal_handler(signal.SIGINT, _stop)
    loop.add_signal_handler(signal.SIGHUP, _reload)

    log.info("startup.complete", agents=list(bundles.keys()))
    await stop.wait()

    log.info("shutdown.begin")
    for poller in pollers:
        poller.stop()
    for task in poll_tasks:
        task.cancel()
    for task in poll_tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    await dispatcher.shutdown()
    await sessions.close()
    await resolver.close()
    log.info("shutdown.complete")
    return 0


def cli() -> None:
    try:
        rc = asyncio.run(run())
    except KeyboardInterrupt:
        rc = 130
    sys.exit(rc)


if __name__ == "__main__":
    cli()
