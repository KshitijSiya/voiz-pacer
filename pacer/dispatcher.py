"""Dispatcher: workers pull borrowers off the queue and place calls."""
import asyncio
import logging

from .clock import SimClock
from .config import PacerConfig
from .retry import RETRYABLE, next_attempt_at
from .scheduler import QueueItem
from .slots import SlotPool
from .store import Borrower, Store
from .telephony import MockTelephony, RateLimited, TelephonyError

log = logging.getLogger("pacer.dispatcher")


class Dispatcher:
    def __init__(self, store: Store, queue: asyncio.Queue, telephony: MockTelephony,
                 slots: SlotPool, clock: SimClock, cfg: PacerConfig):
        self.store = store
        self.queue = queue
        self.tel = telephony
        self.slots = slots
        self.clock = clock
        self.cfg = cfg

    async def handle(self, item: QueueItem) -> None:
        await self.slots.acquire()
        try:
            # Queue items are only hints: duplicates and stale items are normal, the claim decides.
            b = await self.store.claim(item.borrower_id, self.clock.now(), self.cfg.max_attempts_per_day)
            if b is not None:
                await self._call(b)
        finally:
            self.slots.release()  # exactly once per acquire, whatever happened below

    async def _call(self, b: Borrower) -> None:
        attempt_no, attempt_id = b.attempts, None
        try:
            attempt_no = await self.store.increment_attempts(b.id)
            started = self.clock.now()
            attempt_id = await self.store.insert_attempt(b.id, attempt_no, started)

            log.info("dialing borrower=%s name=%s phone=%s due=INR %s attempt=%d",
                     b.id, b.name, b.phone, b.amount_due, attempt_no)
            try:
                result = await asyncio.wait_for(
                    self.tel.dial(b.id, b.phone),
                    timeout=self.cfg.dial_timeout_s / self.clock.speed,
                )
            except RateLimited:
                await self.store.finish_attempt(attempt_id, self.clock.now(), "rate_limited")
                await self.store.schedule_retry(b.id, self.clock.now(), "rate_limited")
                await self.queue.put(QueueItem(b.id, self.clock.now()))
                return
            except TelephonyError as e:
                now = self.clock.now()
                await self.store.finish_attempt(attempt_id, now, "failed")
                await self._after_call(b.id, attempt_no, "failed")
                log.warning("dial failed borrower=%s phone=%s err=%s", b.id, b.phone, e)
                return
            except asyncio.TimeoutError:
                # INVITE went out but the carrier never answered; the vendor won't time it out for us.
                await self.store.finish_attempt(attempt_id, self.clock.now(), "timeout")
                await self._after_call(b.id, attempt_no, "timeout")
                log.warning("dial timed out borrower=%s attempt=%d", b.id, attempt_no)
                return

            await self.store.finish_attempt(attempt_id, self.clock.now(), result.outcome)
            await self._after_call(b.id, attempt_no, result.outcome)
            log.info("call ended borrower=%s phone=%s outcome=%s", b.id, b.phone, result.outcome)
        except Exception:
            log.exception("dial crashed borrower=%s", b.id)
            if attempt_id is not None:
                await self.store.finish_attempt(attempt_id, self.clock.now(), "error")
            await self._after_call(b.id, attempt_no, "failed")

    async def _after_call(self, borrower_id: int, attempt_no: int, outcome: str) -> None:
        if outcome in RETRYABLE and attempt_no < self.cfg.max_attempts_per_day:
            at = next_attempt_at(self.clock.now(), attempt_no, self.cfg)
            await self.store.schedule_retry(borrower_id, at, outcome)
        else:
            await self.store.close(borrower_id, outcome)

    async def worker(self, wid: int, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                item = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                await self.handle(item)
            except Exception:
                log.exception("worker %d: unhandled error for borrower %s", wid, item.borrower_id)
