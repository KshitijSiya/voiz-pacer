"""Pod liveness + recovery of borrowers a dead pod left in_progress.

Every pod heartbeats into the DB and, on the same tick, sweeps rows held by pods that
stopped heartbeating. The sweep is a conditional UPDATE, so all pods can run it at once.
"""
import asyncio
import logging
from datetime import timedelta
from typing import Optional

from .clock import SimClock
from .config import PacerConfig
from .store import Store

log = logging.getLogger("pacer.recovery")


class PodLifecycle:
    def __init__(self, store: Store, clock: SimClock, cfg: PacerConfig, pod_id: str):
        self.store = store
        self.clock = clock
        self.cfg = cfg
        self.pod_id = pod_id
        self.last_heartbeat_ok = None

    async def register(self) -> None:
        """Before the first claim, so no other pod mistakes our rows for a dead pod's."""
        await self._heartbeat()

    async def deregister(self) -> None:
        await self.store.deregister(self.pod_id)

    async def _heartbeat(self) -> None:
        now = self.clock.now()
        await self.store.heartbeat(self.pod_id, now)
        self.last_heartbeat_ok = now

    async def sweep(self) -> list:
        now = self.clock.now()
        ids = await self.store.recover_stranded(
            now, self.cfg.pod_dead_after_s, now + timedelta(minutes=self.cfg.retry_base_minutes))
        if ids:
            log.warning("recovered %d borrowers stranded in_progress by a dead pod", len(ids))
        return ids

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self._heartbeat()
                await self.sweep()
            except Exception:
                log.exception("heartbeat/recovery tick failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.cfg.heartbeat_s / self.clock.speed)
            except asyncio.TimeoutError:
                pass

    def heartbeat_age_s(self) -> Optional[float]:
        if self.last_heartbeat_ok is None:
            return None
        return (self.clock.now() - self.last_heartbeat_ok).total_seconds()
