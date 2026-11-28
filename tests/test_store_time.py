"""C8: due-ness must be judged on instants, not ISO strings; the attempt cap is per day."""
import asyncio
from datetime import datetime, timedelta, timezone

from pacer.clock import IST
from tests.fakes import at, borrower, make_env

UTC = timezone.utc


def _due(env, now):
    return [b.id for b in asyncio.run(env.store.fetch_due(now, env.cfg.max_attempts_per_day, 10))]


def test_retry_written_in_utc_is_not_due_early():
    """09:00 IST written as 03:30+00:00 sorts before '08:45+05:30' as a string."""
    env = make_env([borrower(1, next_attempt_at=datetime(2026, 11, 24, 3, 30, tzinfo=UTC).isoformat())])
    assert _due(env, at(8, 45)) == []
    assert _due(env, at(9, 5)) == [1]


def test_now_in_utc_still_finds_due_ist_rows():
    """09:30 IST passed as 04:00+00:00 must find a row due at 09:00 IST."""
    env = make_env([borrower(1, next_attempt_at=at(9).isoformat())])
    assert _due(env, datetime(2026, 11, 24, 4, 0, tzinfo=UTC)) == [1]


def test_retry_scheduled_in_utc_is_not_claimed_early():
    async def go():
        env = make_env([borrower(1)], start=at(8, 45))
        await env.store.schedule_retry(1, datetime(2026, 11, 24, 3, 30, tzinfo=UTC), "no_answer")  # 09:00 IST
        assert await env.store.claim(1, at(8, 45), 3) is None
        assert await env.store.claim(1, at(9, 1), 3) is not None
    asyncio.run(go())


def test_attempt_cap_resets_the_next_day():
    """max_attempts_per_day: 3 attempts yesterday must not lock the borrower out today."""
    async def go():
        yesterday = timedelta(days=1)
        env = make_env([borrower(1, next_attempt_at=(at(8) - yesterday).isoformat())], start=at(10))
        for h in (9, 10, 11):  # three attempts on 23-Nov
            assert await env.store.claim(1, at(h) - yesterday, 3) is not None
            await env.store.schedule_retry(1, at(h) - yesterday, "no_answer")
        assert await env.store.claim(1, at(12) - yesterday, 3) is None  # cap reached on 23-Nov
        assert [b.id for b in await env.store.fetch_due(at(10), 3, 10)] == [1]
        b = await env.store.claim(1, at(10), 3)
        assert b is not None and b.attempts == 1
    asyncio.run(go())


def test_borrower_who_used_todays_attempts_is_retried_tomorrow_not_closed():
    async def go():
        env = make_env([borrower(1)], mode="ok")
        env.set(1, attempts=2)
        await env.dispatcher.handle(env.item(1))  # 3rd attempt today: no_answer
        row = env.row(1)
        assert row["attempts"] == 3
        assert row["status"] == "pending"
        assert datetime.fromisoformat(row["next_attempt_at"]) == datetime(2026, 11, 25, 8, 0, tzinfo=IST)
    asyncio.run(go())
