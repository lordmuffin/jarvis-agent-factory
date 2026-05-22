"""Entrypoint: load registry → resolve secrets → start Supervisor.

Owns the process lifecycle. SIGHUP triggers a hot reload (diff the
registry, start/stop pollers without restart). SIGTERM/SIGINT shut down
cleanly. A pidfile is written at $JAF_DATA_DIR/jaf.pid so the `factory`
CLI can target this process.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys

from . import pidfile
from .dispatcher import Dispatcher
from .logging_setup import configure as configure_logging
from .logging_setup import get_logger
from .registry import default_registry_path, load
from .secrets import SecretResolver
from .sessions import SessionStore
from .supervisor import Supervisor

log = get_logger(__name__)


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
    dispatcher = Dispatcher({}, sessions, oauth_token=oauth_token)
    supervisor = Supervisor(dispatcher, resolver)

    started = await supervisor.start_initial(agents)
    if started == 0:
        log.error("startup.no_runnable_agents")
        await sessions.close()
        await resolver.close()
        return 2

    pidfile_path = pidfile.write()
    log.info("startup.pidfile", path=str(pidfile_path))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _stop(*_: object) -> None:
        log.info("shutdown.signal_received")
        stop.set()

    def _reload(*_: object) -> None:
        log.info("reload.signal_received")
        asyncio.create_task(supervisor.reload(), name="reload-from-sighup")

    loop.add_signal_handler(signal.SIGTERM, _stop)
    loop.add_signal_handler(signal.SIGINT, _stop)
    loop.add_signal_handler(signal.SIGHUP, _reload)

    log.info("startup.complete", agents=sorted(supervisor.running_agents))
    try:
        await stop.wait()
    finally:
        log.info("shutdown.begin")
        await supervisor.shutdown()
        await dispatcher.shutdown()
        await sessions.close()
        await resolver.close()
        pidfile.unlink(pidfile_path)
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
