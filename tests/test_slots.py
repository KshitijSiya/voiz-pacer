import asyncio

from pacer.slots import SlotPool


def test_acquire_release():
    async def go():
        pool = SlotPool(2)
        await pool.acquire()
        await pool.acquire()
        assert pool.free == 0
        pool.release()
        await asyncio.sleep(0)
        assert pool.free == 1
    asyncio.run(go())


def test_release_never_exceeds_capacity():
    """An extra release would hand out more SIP channels than the trunk is licensed for."""
    async def go():
        pool = SlotPool(2)
        await pool.acquire()
        pool.release()
        try:
            pool.release()
        except Exception:
            pass
        await asyncio.sleep(0)
        assert pool.free <= pool.capacity
    asyncio.run(go())
