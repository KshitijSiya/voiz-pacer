"""C8 / I2 / I4: SIGTERM drain, recovery of rows a dead pod stranded, and a health check that means something."""
import asyncio
from datetime import datetime, timedelta

from pacer.config import PacerConfig
from pacer.health import evaluate
from pacer.main import drain
from pacer.recovery import PodLifecycle
from tests.fakes import borrower, make_env


async def _start_call(env, i=1):
    """Run one worker on borrower i until the dial is placed."""
    await env.queue.put(env.item(i))
    task = asyncio.create_task(env.dispatcher.worker(0, asyncio.Event()))
    while i not in env.tel.dials:
        await asyncio.sleep(0.001)
    return task


# ---- drain on SIGTERM -----------------------------------------------------------

def test_drain_lets_a_call_in_progress_finish():
    """Scale-in at 18:00 cut 30+ calls mid-conversation: stopTimeout 30 s and no drain."""
    async def go():
        env = make_env([borrower(1)], mode="ok", call_s=60)  # well inside the 100 s drain budget
        worker = await _start_call(env)
        cut = await drain(env.dispatcher, [worker], env.cfg.drain_timeout_s)
        assert cut == 0
        assert [a["outcome"] for a in env.attempts(1)] == ["no_answer"]
        assert env.row(1)["status"] == "pending"
        assert env.slots.free == env.cfg.max_concurrency
    asyncio.run(go())


def test_drain_deadline_records_the_cut_off_call_and_schedules_a_retry():
    """A call that outlives the drain budget must not be left in_progress."""
    async def go():
        env = make_env([borrower(1)], mode="hang")
        worker = await _start_call(env)
        cut = await drain(env.dispatcher, [worker], env.cfg.drain_timeout_s)
        assert cut == 1
        row = env.row(1)
        assert row["status"] == "pending"
        assert row["attempts"] == 1  # the call was placed, so it counts
        assert datetime.fromisoformat(row["next_attempt_at"]) > env.clock.now()
        (a,) = env.attempts(1)
        assert a["outcome"] == "interrupted" and a["ended_at"] is not None
        assert env.slots.free == env.cfg.max_concurrency
    asyncio.run(go())


def test_drain_gives_back_a_borrower_claimed_but_not_yet_dialed():
    """Waiting for a vendor start token when SIGTERM lands: no call was placed, refund at once."""
    async def go():
        env = make_env([borrower(1)], mode="ok")
        env.store.db.execute("UPDATE dial_start_tokens SET last_used_at = ?", (env.clock.now().isoformat(),))
        env.store.db.commit()
        await env.queue.put(env.item(1))
        worker = asyncio.create_task(env.dispatcher.worker(0, asyncio.Event()))
        while env.row(1)["status"] != "in_progress":
            await asyncio.sleep(0.001)
        t0 = asyncio.get_running_loop().time()
        cut = await drain(env.dispatcher, [worker], env.cfg.drain_timeout_s)
        assert asyncio.get_running_loop().time() - t0 < 0.05  # didn't sit out the token wait (~80 sim s)
        assert cut == 0 and env.tel.dials == []
        row = env.row(1)
        assert row["status"] == "pending" and row["attempts"] == 0
        assert datetime.fromisoformat(row["next_attempt_at"]) <= env.clock.now()  # any pod may take it now
    asyncio.run(go())


def test_draining_pod_takes_no_new_calls():
    async def go():
        env = make_env([borrower(1)], mode="ok")
        env.dispatcher.begin_drain()
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == [] and env.row(1)["status"] == "pending"
    asyncio.run(go())


# ---- recovery of rows stranded by a dead pod ------------------------------------

def _pods(env):
    cfg = env.cfg
    return PodLifecycle(env.store, env.clock, cfg, "pod-a"), PodLifecycle(env.store, env.clock, cfg, "pod-b")


def test_borrower_stranded_by_a_dead_pod_is_recovered():
    """Pod A is SIGKILLed mid-call: its row must not stay in_progress forever."""
    async def go():
        env = make_env([borrower(1)])
        a, b = _pods(env)
        await a.register()
        assert await env.store.claim(1, env.clock.now(), 3, "pod-a") is not None
        await env.store.insert_attempt(1, 1, env.clock.now())
        later = env.clock.now() + timedelta(seconds=env.cfg.pod_dead_after_s + 1)
        await env.store.heartbeat("pod-b", later)
        assert await env.store.recover_stranded(later, env.cfg.pod_dead_after_s, later + timedelta(minutes=30)) == [1]
        row = env.row(1)
        assert row["status"] == "pending" and row["claimed_by"] is None
        assert row["attempts"] == 1  # unknown whether the borrower was rung: keep it counted
        assert datetime.fromisoformat(row["next_attempt_at"]) >= later + timedelta(minutes=30)
        assert env.attempts(1)[0]["outcome"] == "abandoned"
    asyncio.run(go())


def test_live_pods_calls_are_not_recovered():
    async def go():
        env = make_env([borrower(1)])
        a, b = _pods(env)
        await a.register()
        await b.register()
        await env.store.claim(1, env.clock.now(), 3, "pod-a")
        assert await b.sweep() == []
        assert env.row(1)["status"] == "in_progress"
    asyncio.run(go())


def test_dispatcher_claims_under_its_pod_id():
    async def go():
        env = make_env([borrower(1)], mode="hang")
        env.dispatcher.pod_id = "pod-a"
        await _start_call(env)
        assert env.row(1)["claimed_by"] == "pod-a"
    asyncio.run(go())


# ---- health ---------------------------------------------------------------------

def test_health_fails_when_every_slot_has_leaked():
    """24-Nov: all 40 slots leaked by 11:00 and the `exit 0` health check stayed green."""
    async def go():
        cfg = PacerConfig(max_concurrency=2)
        env = make_env([borrower(1)], cfg=cfg)
        pod = PodLifecycle(env.store, env.clock, cfg, "local")
        await pod.register()
        assert evaluate(env.dispatcher, pod, [])[0] == "ok"
        await env.slots.acquire()
        await env.slots.acquire()
        env.dispatcher.last_slot_release = env.clock.now() - timedelta(seconds=cfg.dial_timeout_s + 300)
        pod.last_heartbeat_ok = env.clock.now()
        status, problems = evaluate(env.dispatcher, pod, [])
        assert status == "unhealthy" and "slots" in problems[0]
    asyncio.run(go())


def test_health_fails_when_db_heartbeat_is_stale():
    async def go():
        env = make_env([borrower(1)])
        pod = PodLifecycle(env.store, env.clock, env.cfg, "local")
        await pod.register()
        pod.last_heartbeat_ok = env.clock.now() - timedelta(seconds=env.cfg.pod_dead_after_s + 1)
        assert evaluate(env.dispatcher, pod, [])[0] == "unhealthy"
    asyncio.run(go())
