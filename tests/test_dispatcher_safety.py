"""Regression tests for INC-2411 dispatcher failures (C1-C5 in the RCA)."""
import asyncio
from collections import Counter
from datetime import datetime

from pacer.config import PacerConfig
from pacer.dispatcher import Dispatcher
from pacer.scheduler import Scheduler
from pacer.slots import SlotPool
from pacer.telephony import MockTelephony
from tests.fakes import at, borrower, make_env


# ---- C1: a hung INVITE must not leak a slot or strand the borrower -------------

def test_hung_invite_releases_slot_and_schedules_retry():
    """The INVITE was sent (counts as an attempt) but never answered: treat as no answer."""
    async def go():
        env = make_env([borrower(1)], mode="hang")
        await env.dispatcher.handle(env.item(1))
        await asyncio.sleep(0)
        assert env.slots.free == env.cfg.max_concurrency
        row = env.row(1)
        assert row["status"] == "pending"
        assert row["attempts"] == 1
        assert datetime.fromisoformat(row["next_attempt_at"]) > at(10)
        assert env.attempts(1)[0]["ended_at"] is not None
    asyncio.run(go())


def test_unexpected_error_still_releases_slot():
    async def go():
        env = make_env([borrower(1)], mode="boom")
        try:
            await env.dispatcher.handle(env.item(1))
        except Exception:
            pass
        await asyncio.sleep(0)
        assert env.slots.free == env.cfg.max_concurrency
        assert env.row(1)["status"] != "in_progress"
    asyncio.run(go())


def test_pacer_keeps_dialing_after_more_hangs_than_slots():
    """Restarting the pod 'fixed' it only because a restart frees leaked slots."""
    async def go():
        cfg = PacerConfig(max_concurrency=2, workers=2)
        env = make_env([borrower(i) for i in range(1, 7)], mode="hang", speed=12_000, cfg=cfg)
        for i in range(1, 7):
            await env.queue.put(env.item(i))
        await env.run_workers(2, until=lambda e: len(set(e.tel.dials)) == 6)
        assert sorted(set(env.tel.dials)) == [1, 2, 3, 4, 5, 6]
    asyncio.run(go())


# ---- C2: the same borrower must never be on two calls at once ------------------

def test_duplicate_queue_items_dial_once():
    """Two scheduler replicas (or SQS redelivery) can enqueue the same borrower twice."""
    async def go():
        env = make_env([borrower(1)], mode="ok")
        await asyncio.gather(env.dispatcher.handle(env.item(1)), env.dispatcher.handle(env.item(1)))
        assert env.tel.dials == [1]
    asyncio.run(go())


def test_two_scheduler_replicas_dial_each_borrower_once():
    async def go():
        env = make_env([borrower(i) for i in range(1, 21)], mode="ok")
        replicas = [Scheduler(f"sched-{i}", env.store, env.queue, env.clock, env.cfg) for i in range(2)]
        await asyncio.gather(*(s.tick() for s in replicas))
        await env.run_workers(40, until=lambda e: e.queue.empty() and e.slots.free == e.cfg.max_concurrency)
        counts = Counter(env.tel.dials)
        assert set(counts) == set(range(1, 21))
        assert max(counts.values()) == 1
    asyncio.run(go())


# ---- C3: eligibility is re-checked at dial time, not only at enqueue -----------

def test_closed_borrower_not_redialed_from_stale_queue_item():
    """Borrower promised to pay; an older queue item for them must not dial again."""
    async def go():
        env = make_env([borrower(1)], mode="ok")
        env.set(1, status="done", last_outcome="ptp", attempts=1)
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == []
    asyncio.run(go())


def test_retry_not_dialed_before_its_backoff():
    async def go():
        env = make_env([borrower(1, next_attempt_at=at(12).isoformat())], mode="ok", start=at(10))
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == []
    asyncio.run(go())


def test_attempt_cap_enforced_at_dial_time():
    async def go():
        env = make_env([borrower(1)], mode="ok")
        env.set(1, attempts=3)
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == []
    asyncio.run(go())


# ---- C4/C5: a 429 means the call was NOT placed --------------------------------

def test_rate_limited_dial_does_not_burn_an_attempt():
    """'3/3 attempts used with 0-1 rings': 429s were counted as attempts."""
    async def go():
        env = make_env([borrower(1)], mode="429")
        await env.dispatcher.handle(env.item(1))
        row = env.row(1)
        assert row["attempts"] == 0
        assert row["status"] == "pending"
        assert datetime.fromisoformat(row["next_attempt_at"]) > at(10)
    asyncio.run(go())


def test_rate_limited_dial_is_not_retried_in_a_hot_loop():
    async def go():
        env = make_env([borrower(1)], mode="429", speed=1200)
        await env.queue.put(env.item(1))
        await env.run_workers(1, until=lambda e: False, max_real_s=0.5)  # ~10 sim minutes
        assert len(env.tel.dials) <= 1
    asyncio.run(go())


def test_dispatcher_paces_call_starts_under_vendor_limit():
    """Vendor allows 30 starts / 60 s. 40 workers firing at once guarantees 429s."""
    async def go():
        env = make_env([borrower(i) for i in range(1, 121)], speed=1200)
        env.tel = env.dispatcher.tel = MockTelephony(env.clock, seed=7, hang_rate=0.0)
        for i in range(1, 121):
            await env.queue.put(env.item(i))
        await env.run_workers(40, until=lambda e: False, max_real_s=0.15)  # ~3 sim minutes
        assert len(env.tel.cdrs) >= 30
        assert env.tel.rate_limited == 0
    asyncio.run(go())


def test_rate_limited_retries_back_off_with_jitter():
    """After a 429 every borrower waits at least one vendor window, and they don't all retry at once."""
    async def go():
        env = make_env([borrower(i) for i in range(1, 11)], mode="429")
        start = env.clock.now()
        await asyncio.gather(*(env.dispatcher.handle(env.item(i)) for i in range(1, 11)))
        retry_at = [datetime.fromisoformat(env.row(i)["next_attempt_at"]) for i in range(1, 11)]
        assert all((t - start).total_seconds() >= 60 for t in retry_at)
        assert len(set(retry_at)) > 1
    asyncio.run(go())


def test_two_pods_share_one_vendor_start_budget():
    """The 30 starts/min limit is per trunk, not per pod: two pods together must stay under it."""
    async def go():
        env = make_env([borrower(i) for i in range(1, 241)], speed=1200)
        env.tel = env.dispatcher.tel = MockTelephony(env.clock, seed=7, hang_rate=0.0)
        pod_b = Dispatcher(env.store, env.queue, env.tel, SlotPool(env.cfg.max_concurrency), env.clock, env.cfg)
        for i in range(1, 241):
            await env.queue.put(env.item(i))
        stop = asyncio.Event()
        tasks = [asyncio.create_task(d.worker(w, stop)) for d in (env.dispatcher, pod_b) for w in range(40)]
        await asyncio.sleep(0.15)  # ~3 sim minutes
        stop.set()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert len(env.tel.cdrs) >= 30
        assert env.tel.rate_limited == 0
    asyncio.run(go())
