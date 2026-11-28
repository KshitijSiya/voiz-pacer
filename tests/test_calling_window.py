"""C6: legal window is [08:00, 19:00) IST by call start, checked when the dial happens.

within_calling_window() is the legal rule only. can_start_call() adds the operational
buffer (D-002/D-013: no new dials in the last 10 minutes, so a call ends near 19:00).
"""
import asyncio
from datetime import datetime, timezone

from pacer.clock import IST
from pacer.compliance import within_calling_window
from pacer.config import PacerConfig
from tests.fakes import at, borrower, make_env

cfg = PacerConfig()
UTC = timezone.utc


def test_window_end_is_exclusive():
    """Lender CDR audit: calls at 19:20 and 19:41."""
    assert within_calling_window(at(18, 59), cfg)
    for h, m in [(19, 0), (19, 20), (19, 41), (19, 59)]:
        assert not within_calling_window(at(h, m), cfg), f"{h}:{m:02d}"


def test_no_new_dials_in_last_ten_minutes():
    from pacer.compliance import can_start_call
    assert can_start_call(at(8, 0), cfg)
    assert can_start_call(at(18, 49), cfg)
    assert not can_start_call(at(18, 50), cfg)
    assert not can_start_call(at(18, 55), cfg)
    assert not can_start_call(at(19, 20), cfg)
    assert not can_start_call(at(7, 59), cfg)


def test_window_start_is_inclusive():
    assert within_calling_window(at(8, 0), cfg)
    assert not within_calling_window(at(7, 59), cfg)


def test_window_is_judged_in_ist_whatever_the_input_timezone():
    assert within_calling_window(at(3, 0, UTC), cfg)       # 08:30 IST
    assert within_calling_window(at(13, 0, UTC), cfg)      # 18:30 IST
    assert not within_calling_window(at(14, 0, UTC), cfg)  # 19:30 IST


def _not_dialed_and_unclaimed(start):
    async def go():
        env = make_env([borrower(1)], mode="ok", start=start)
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == []
        row = env.row(1)
        assert row["status"] == "pending"
        assert row["attempts"] == 0
    asyncio.run(go())


def test_queued_borrower_not_dialed_after_window_closes():
    """Backlog enqueued before 19:00 drained after it."""
    _not_dialed_and_unclaimed(at(19, 5))


def test_queued_borrower_not_dialed_inside_closing_buffer():
    _not_dialed_and_unclaimed(at(18, 52))


def test_next_window_open_is_the_next_0800_ist():
    from pacer.compliance import next_window_open
    assert next_window_open(at(18, 55), cfg) == datetime(2026, 11, 25, 8, 0, tzinfo=IST)
    assert next_window_open(at(19, 30), cfg) == datetime(2026, 11, 25, 8, 0, tzinfo=IST)
    assert next_window_open(at(7, 0), cfg) == datetime(2026, 11, 24, 8, 0, tzinfo=IST)
    assert next_window_open(at(20, 0, UTC), cfg) == datetime(2026, 11, 25, 8, 0, tzinfo=IST)  # 01:30 IST


def test_cutoff_passing_while_waiting_for_start_token_defers_to_next_morning():
    """Claimed at 18:49, but no vendor start token until ~18:50:20: refund and retry at 08:00 tomorrow."""
    async def go():
        env = make_env([borrower(1)], mode="ok", start=at(18, 49))
        env.store.db.execute("UPDATE dial_start_tokens SET last_used_at = ?", (at(18, 49).isoformat(),))
        env.store.db.commit()
        await env.dispatcher.handle(env.item(1))
        assert env.tel.dials == []
        row = env.row(1)
        assert row["status"] == "pending"
        assert row["attempts"] == 0
        assert datetime.fromisoformat(row["next_attempt_at"]) == datetime(2026, 11, 25, 8, 0, tzinfo=IST)
        assert env.slots.free == env.cfg.max_concurrency
    asyncio.run(go())
