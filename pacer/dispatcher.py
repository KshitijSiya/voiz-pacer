"""Dispatcher: workers pull borrowers off the queue and place calls."""
import asyncio
import logging
import random
from datetime import timedelta

from .clock import SimClock
from .compliance import can_start_call, next_window_open
from .config import PacerConfig
from .retry import RETRYABLE, next_attempt_at
from .scheduler import QueueItem
from .slots import SlotPool
from .store import Borrower, Store
from .telephony import MockTelephony, RateLimited, TelephonyError

log = logging.getLogger("pacer.dispatcher")


class Draining(Exception):
    """Shutdown began before this call was placed."""


class Dispatcher:
    def __init__(self, store: Store, queue: asyncio.Queue, telephony: MockTelephony,
                 slots: SlotPool, clock: SimClock, cfg: PacerConfig, pod_id: str = "local"):
        self.store = store
        self.queue = queue
        self.tel = telephony
        self.slots = slots
        self.clock = clock
        self.cfg = cfg
        self.pod_id = pod_id
        self.rng = random.Random()
        self.draining = asyncio.Event()
        self.last_slot_release = clock.now()  # health: a pool that's full and never frees = leaked slots
        store.ensure_start_tokens(cfg.dial_starts_per_window)

    def begin_drain(self) -> None:
        """SIGTERM: take no new work; calls already ringing are left to finish."""
        self.draining.set()

    async def handle(self, item: QueueItem) -> None:
        await self.slots.acquire()
        try:
            if self.draining.is_set():
                return  # the queue item is a hint; the row is untouched, another pod picks it up
            if not can_start_call(self.clock.now(), self.cfg):
                return  # backlog left over from before the cutoff; the scheduler re-offers it tomorrow
            # Queue items are only hints: duplicates and stale items are normal, the claim decides.
            b = await self.store.claim(item.borrower_id, self.clock.now(), self.cfg.max_attempts_per_day,
                                       self.pod_id)
            if b is not None:
                await self._call(b)
        finally:
            self.slots.release()  # exactly once per acquire, whatever happened below
            self.last_slot_release = self.clock.now()

    async def _wait_for_start_token(self) -> None:
        while True:
            if self.draining.is_set():
                raise Draining()
            wait = await self.store.take_dial_start(
                self.clock.now(), self.cfg.dial_starts_per_window,
                self.cfg.dial_start_window_s + self.cfg.dial_start_guard_s)
            if wait is None:
                return
            wait += self.rng.uniform(0, 2)  # jitter so waiters don't all wake together
            try:  # sleep, but wake at once if a drain starts
                await asyncio.wait_for(self.draining.wait(), timeout=wait / self.clock.speed)
            except asyncio.TimeoutError:
                pass

    async def _call(self, b: Borrower) -> None:
        attempt_no, attempt_id, dialing = b.attempts, None, False  # claim() already counted this attempt
        try:
            attempt_id = await self.store.insert_attempt(b.id, attempt_no, self.clock.now())
            try:
                await self._wait_for_start_token()
            except Draining:
                await self._give_back(b.id, attempt_id, self.clock.now(), "shutdown")
                return
            now = self.clock.now()
            if not can_start_call(now, self.cfg):
                # Cutoff passed while waiting for a start token: no call placed, so refund and try tomorrow.
                await self.store.finish_attempt(attempt_id, now, "window_closed")
                await self.store.return_unplaced_attempt(b.id, next_window_open(now, self.cfg), "window_closed")
                log.info("window closed before dial borrower=%s", b.id)
                return

            log.info("dialing borrower=%s attempt=%d", b.id, attempt_no)
            dialing = True
            try:
                result = await asyncio.wait_for(
                    self.tel.dial(b.id, b.phone),
                    timeout=self.cfg.dial_timeout_s / self.clock.speed,
                )
            except RateLimited:
                # 429 = call never placed: refund the attempt, retry after the vendor window, jittered.
                now = self.clock.now()
                retry_at = now + timedelta(seconds=self.cfg.rate_limit_backoff_s * (1 + self.rng.random()))
                await self.store.finish_attempt(attempt_id, now, "rate_limited")
                await self.store.return_unplaced_attempt(b.id, retry_at, "rate_limited")
                log.warning("dial rate limited borrower=%s", b.id)
                return
            except TelephonyError as e:
                now = self.clock.now()
                await self.store.finish_attempt(attempt_id, now, "failed")
                await self._after_call(b.id, attempt_no, "failed")
                log.warning("dial failed borrower=%s attempt=%d err=%s", b.id, attempt_no, e)
                return
            except asyncio.TimeoutError:
                # INVITE went out but the carrier never answered; the vendor won't time it out for us.
                await self.store.finish_attempt(attempt_id, self.clock.now(), "timeout")
                await self._after_call(b.id, attempt_no, "timeout")
                log.warning("dial timed out borrower=%s attempt=%d", b.id, attempt_no)
                return

            await self.store.finish_attempt(attempt_id, self.clock.now(), result.outcome)
            await self._after_call(b.id, attempt_no, result.outcome)
            log.info("call ended borrower=%s attempt=%d outcome=%s", b.id, attempt_no, result.outcome)
        except asyncio.CancelledError:
            # Drain deadline hit (or the process is being torn down). Leave the row consistent
            # before we go, so it isn't stranded in_progress until another pod's recovery sweep.
            now = self.clock.now()
            if dialing:  # call was placed and got cut off: it counts, retry with normal backoff
                if attempt_id is not None:
                    await self.store.finish_attempt(attempt_id, now, "interrupted")
                await self._after_call(b.id, attempt_no, "interrupted")
                log.warning("call interrupted by shutdown borrower=%s attempt=%d", b.id, attempt_no)
            else:
                await self._give_back(b.id, attempt_id, now, "shutdown")
            raise
        except Exception:
            log.exception("dial crashed borrower=%s", b.id)
            if attempt_id is not None:
                await self.store.finish_attempt(attempt_id, self.clock.now(), "error")
            await self._after_call(b.id, attempt_no, "failed")

    async def _give_back(self, borrower_id: int, attempt_id, now, reason: str) -> None:
        """No call was placed: refund the attempt and make the borrower due now, for any pod."""
        if attempt_id is not None:
            await self.store.finish_attempt(attempt_id, now, reason)
        await self.store.return_unplaced_attempt(borrower_id, now, reason)

    async def _after_call(self, borrower_id: int, attempt_no: int, outcome: str) -> None:
        if outcome not in RETRYABLE:
            await self.store.close(borrower_id, outcome)
            return
        now = self.clock.now()
        if attempt_no < self.cfg.max_attempts_per_day:
            at = next_attempt_at(now, attempt_no, self.cfg)
        else:
            at = next_window_open(now, self.cfg)  # today's cap is used up; the count resets tomorrow
        await self.store.schedule_retry(borrower_id, at, outcome)

    async def worker(self, wid: int, stop: asyncio.Event) -> None:
        while not stop.is_set() and not self.draining.is_set():
            try:
                item = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            try:
                await self.handle(item)
            except Exception:
                log.exception("worker %d: unhandled error for borrower %s", wid, item.borrower_id)
