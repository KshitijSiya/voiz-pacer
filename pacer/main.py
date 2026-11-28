"""Service entrypoint (what the container runs).

Wires the same components as the simulator. In this repo the queue and store
are in-memory stand-ins for SQS and RDS.

Shutdown (ECS sends SIGTERM, then SIGKILL after stopTimeout, at most 120 s on Fargate):
stop scheduling, take no new calls, give back borrowers that were claimed but not yet
dialed, let calls in progress finish for up to drain_timeout_s, then cut off the rest
and record them as interrupted (retried later). Anything a SIGKILL still strands is
recovered by the other pods' sweep (pacer/recovery.py).
"""
import asyncio
import logging
import os
import signal
import socket
import uuid
from datetime import datetime
from typing import List

from .clock import IST, SimClock
from .config import PacerConfig
from .dispatcher import Dispatcher
from .health import DEFAULT_PORT, start_server
from .logging_utils import setup_logging
from .recovery import PodLifecycle
from .scheduler import Scheduler
from .slots import SlotPool
from .store import Store
from .telephony import MockTelephony

log = logging.getLogger("pacer.main")


async def drain(dispatcher: Dispatcher, workers: List[asyncio.Task], timeout_s: float) -> int:
    """Returns how many workers were still busy at the deadline and had to be cut off."""
    dispatcher.begin_drain()
    if not workers:
        return 0
    _, busy = await asyncio.wait(workers, timeout=timeout_s / dispatcher.clock.speed)
    for t in busy:
        t.cancel()
    await asyncio.gather(*busy, return_exceptions=True)
    return len(busy)


def install_signal_handlers(shutdown: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except (NotImplementedError, RuntimeError):  # Windows dev box
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(shutdown.set))


async def serve() -> None:
    cfg = PacerConfig(
        max_concurrency=int(os.getenv("MAX_CONCURRENCY", "40")),
        drain_timeout_s=int(os.getenv("DRAIN_TIMEOUT_S", "100")),
    )
    clock = SimClock(datetime.now(IST), speed=1.0)
    setup_logging(os.getenv("LOG_PATH") or None)  # unset = stdout, which awslogs ships
    pod_id = os.getenv("POD_ID") or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    store = Store(clock)
    queue: asyncio.Queue = asyncio.Queue()
    slots = SlotPool(cfg.max_concurrency)
    dispatcher = Dispatcher(store, queue, MockTelephony(clock), slots, clock, cfg, pod_id=pod_id)
    pod = PodLifecycle(store, clock, cfg, pod_id)
    await pod.register()

    shutdown, stop_pod = asyncio.Event(), asyncio.Event()
    install_signal_handlers(shutdown)

    workers = [asyncio.create_task(dispatcher.worker(i, asyncio.Event())) for i in range(cfg.workers)]
    heartbeat = asyncio.create_task(pod.run(stop_pod))
    scheduler = []
    if os.getenv("RUN_SCHEDULER", "true") == "true":  # safe on every pod: the DB claim dedupes
        scheduler.append(asyncio.create_task(Scheduler("sched", store, queue, clock, cfg).run(asyncio.Event())))
    health = await start_server(dispatcher, pod, workers + [heartbeat] + scheduler,
                                int(os.getenv("HEALTH_PORT", DEFAULT_PORT)))
    log.info("pacer started pod=%s slots=%d", pod_id, cfg.max_concurrency)

    await shutdown.wait()
    log.info("shutdown signal: draining, %d calls in progress", slots.in_use)
    for t in scheduler:  # cancel, don't wait: it only enqueues hints, and it sleeps 60 s between ticks
        t.cancel()
    cut = await drain(dispatcher, workers, cfg.drain_timeout_s)
    stop_pod.set()  # heartbeat kept running during the drain so nobody "recovered" our live calls
    await asyncio.gather(heartbeat, *scheduler, return_exceptions=True)
    await pod.deregister()
    health.close()
    log.info("drained; %d calls cut off at the deadline and scheduled for retry", cut)


if __name__ == "__main__":
    asyncio.run(serve())
