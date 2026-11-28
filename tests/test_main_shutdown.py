"""End to end through pacer.main.serve(): healthy while running, exits promptly on a stop signal."""
import asyncio
import signal
import time

from pacer import main
from pacer.health import probe


def test_serve_reports_healthy_then_stops_well_inside_the_stop_timeout(monkeypatch):
    """The scheduler sleeps 60 s between ticks; waiting for it would eat half of Fargate's 120 s."""
    monkeypatch.setenv("HEALTH_PORT", "18081")
    monkeypatch.delenv("LOG_PATH", raising=False)
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}

    async def go():
        task = asyncio.create_task(main.serve())
        for _ in range(100):
            if await asyncio.to_thread(probe, 18081) == 0:
                break
            await asyncio.sleep(0.05)
        assert await asyncio.to_thread(probe, 18081) == 0
        t0 = time.monotonic()
        signal.raise_signal(signal.SIGINT)
        await asyncio.wait_for(task, timeout=10)
        return time.monotonic() - t0

    try:
        assert asyncio.run(go()) < 5
    finally:
        for s, h in saved.items():
            signal.signal(s, h)
