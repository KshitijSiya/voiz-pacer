"""Test doubles and a small harness for driving the Dispatcher directly."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import List

from pacer.clock import IST, SimClock
from pacer.config import PacerConfig
from pacer.dispatcher import Dispatcher
from pacer.slots import SlotPool
from pacer.store import Store
from pacer.scheduler import QueueItem
from pacer.telephony import CallResult, RateLimited, TelephonyError

# Same speed as the sim. Faster speeds break on Windows: its ~15 ms timer granularity
# turns tiny sleeps into hours of sim drift and makes normal calls hit the dial timeout.
FAST = 1200.0


def at(h, m=0, tz=IST):
    return datetime(2026, 11, 24, h, m, tzinfo=tz)


def borrower(i, **over):
    row = {
        "id": i,
        "lender_id": "LENDER_A",
        "name": f"Testname{i} Testsurname",
        "phone": f"98765{i:05d}",
        "amount_due": 54321,
        "next_attempt_at": at(8).isoformat(),
    }
    row.update(over)
    return row


class FakeTelephony:
    """Same dial() signature as the vendor. `mode` decides what every dial does."""

    def __init__(self, clock: SimClock, mode: str = "ok", call_s: float = 30.0):
        self.clock = clock
        self.mode = mode
        self.call_s = call_s
        self.dials: List[int] = []

    async def dial(self, borrower_id: int, phone: str) -> CallResult:
        self.dials.append(borrower_id)
        if self.mode == "429":
            raise RateLimited("429 Too Many Requests")
        if self.mode == "hang":
            await asyncio.Event().wait()  # INVITE that never gets a final response
        if self.mode == "fail":
            raise TelephonyError("503 carrier unavailable")
        if self.mode == "boom":
            raise RuntimeError("unexpected client bug")
        await self.clock.sleep(self.call_s)
        return CallResult("no_answer", self.call_s)


@dataclass
class Env:
    clock: SimClock
    store: Store
    queue: asyncio.Queue
    tel: object
    slots: SlotPool
    cfg: PacerConfig
    dispatcher: Dispatcher = field(init=False)

    def __post_init__(self):
        self.dispatcher = Dispatcher(self.store, self.queue, self.tel, self.slots, self.clock, self.cfg)

    def row(self, i):
        return next(r for r in self.store.snapshot() if r["id"] == i)

    def set(self, i, **cols):
        sets = ", ".join(f"{k} = ?" for k in cols)
        self.store.db.execute(f"UPDATE borrowers SET {sets} WHERE id = ?", (*cols.values(), i))
        self.store.db.commit()

    def item(self, i):
        return QueueItem(i, self.clock.now())

    async def run_workers(self, n, until, max_real_s=2.0):
        """Run n dispatcher workers until `until(self)` is true or max_real_s passes."""
        stop = asyncio.Event()
        tasks = [asyncio.create_task(self.dispatcher.worker(w, stop)) for w in range(n)]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_real_s
        while not until(self) and loop.time() < deadline:
            await asyncio.sleep(0.005)
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def attempts(self, i):
        return [a for a in self.store.attempts_snapshot() if a["borrower_id"] == i]


def make_env(rows, mode="ok", start=None, speed=FAST, cfg=None, tel=None, call_s=30.0) -> Env:
    clock = SimClock(start or at(10), speed=speed)
    cfg = cfg or PacerConfig()
    store = Store(clock)
    store.seed(rows)
    tel = tel or FakeTelephony(clock, mode, call_s)
    return Env(clock, store, asyncio.Queue(), tel, SlotPool(cfg.max_concurrency), cfg)
