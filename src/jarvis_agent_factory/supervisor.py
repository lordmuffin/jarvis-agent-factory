"""Supervisor — owns the live set of bot pollers and reloads them on demand.

main.py instantiates one Supervisor and wires SIGHUP → `reload()`. The
supervisor diffs the freshly-loaded registry against its current state:

  - new agents (name not currently polling): resolve token, validate via
    getMe, register with the Dispatcher, start a BotPoller task;
  - removed agents (currently polling but no longer in the registry):
    cancel the BotPoller, unregister from the Dispatcher (which also
    cancels per-chat workers);
  - existing agents (same name): left alone. We do NOT detect bot_token_ref
    rotation in v1; that's a "stop the agent, rename it" operation.

Reload is serialized by an asyncio.Lock so two SIGHUPs landing in flight
don't race.
"""

from __future__ import annotations

import asyncio
import contextlib

from .dispatcher import AgentBundle, Dispatcher
from .ingress import BotPoller, get_me
from .logging_setup import get_logger
from .registry import AgentConfig, default_registry_path, load
from .secrets import SecretResolver
from .vaultsync import VaultSyncError, sync_in

log = get_logger(__name__)


class Supervisor:
    def __init__(
        self,
        dispatcher: Dispatcher,
        resolver: SecretResolver,
    ) -> None:
        self._dispatcher = dispatcher
        self._resolver = resolver
        self._poll_tasks: dict[str, asyncio.Task[None]] = {}
        self._pollers: dict[str, BotPoller] = {}
        self._reload_lock = asyncio.Lock()

    @property
    def running_agents(self) -> set[str]:
        return set(self._poll_tasks)

    async def start_initial(self, agents: list[AgentConfig]) -> int:
        """Bring up pollers for the initial registry. Returns count started."""
        bundles = await self._bundle_all(agents)
        for bundle in bundles.values():
            await self._prepare_vault(bundle.config)
            self._dispatcher.register_agent(bundle)
            self._spawn_poller(bundle)
        return len(bundles)

    async def _prepare_vault(self, agent: AgentConfig) -> None:
        """Run sync_in for `agent`. Failure is logged but non-fatal — the
        agent still starts polling so we don't leave a bot dead on a
        transient NFS hiccup."""
        try:
            result = await sync_in(agent)
            log.info(
                "supervisor.sync_in_done",
                agent=agent.name,
                files=result.files,
                deleted=result.deleted,
            )
        except VaultSyncError:
            log.exception("supervisor.sync_in_failed", agent=agent.name)

    async def reload(self, registry_path=None) -> dict[str, int]:
        """Diff the on-disk registry against running pollers; reconcile.

        Returns a counts dict for logging/testing: {added, removed, kept}.
        """
        async with self._reload_lock:
            path = registry_path or default_registry_path()
            try:
                fresh = load(path)
            except Exception:
                log.exception("reload.registry_invalid", path=str(path))
                return {"added": 0, "removed": 0, "kept": 0, "error": 1}

            fresh_by_name = {a.name: a for a in fresh}
            current = set(self._poll_tasks)
            wanted = set(fresh_by_name)

            to_remove = current - wanted
            to_add = wanted - current
            kept = current & wanted

            removed = 0
            for name in to_remove:
                await self._stop_poller(name)
                removed += 1

            added_bundles: dict[str, AgentBundle] = {}
            if to_add:
                added_bundles = await self._bundle_all(
                    [fresh_by_name[n] for n in to_add]
                )
                for bundle in added_bundles.values():
                    await self._prepare_vault(bundle.config)
                    self._dispatcher.register_agent(bundle)
                    self._spawn_poller(bundle)

            log.info(
                "reload.complete",
                added=list(added_bundles),
                removed=list(to_remove),
                kept=list(kept),
            )
            return {
                "added": len(added_bundles),
                "removed": removed,
                "kept": len(kept),
            }

    async def shutdown(self) -> None:
        for poller in self._pollers.values():
            poller.stop()
        for task in self._poll_tasks.values():
            task.cancel()
        for task in self._poll_tasks.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._poll_tasks.clear()
        self._pollers.clear()

    async def _bundle_all(
        self, agents: list[AgentConfig]
    ) -> dict[str, AgentBundle]:
        bundles: dict[str, AgentBundle] = {}
        for agent in agents:
            try:
                token = await self._resolver.resolve(agent.bot_token_ref)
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

    def _spawn_poller(self, bundle: AgentBundle) -> None:
        name = bundle.config.name
        poller = BotPoller(
            bot_id=name,
            bot_token=bundle.bot_token,
            handler=self._dispatcher.handle,
        )
        task = asyncio.create_task(poller.run(), name=f"poll-{name}")
        self._pollers[name] = poller
        self._poll_tasks[name] = task

    async def _stop_poller(self, name: str) -> None:
        poller = self._pollers.pop(name, None)
        task = self._poll_tasks.pop(name, None)
        if poller is not None:
            poller.stop()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._dispatcher.unregister_agent(name)
