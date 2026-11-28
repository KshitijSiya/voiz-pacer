"""Compliance rules for outbound collections calls.

All judgements are made on IST wall-clock time, whatever timezone the input carries.
"""
from datetime import datetime, timedelta

from .clock import IST
from .config import PacerConfig


def within_calling_window(now: datetime, cfg: PacerConfig) -> bool:
    """Legal rule: a call may start in [window_start, window_end) IST."""
    t = now.astimezone(IST).time()
    return cfg.window_start <= t < cfg.window_end


def can_start_call(now: datetime, cfg: PacerConfig) -> bool:
    """Operational rule for starting a dial: the legal window minus a closing buffer,
    so a call started late still ends near window_end."""
    if not within_calling_window(now, cfg):
        return False
    local = now.astimezone(IST)
    end = local.replace(hour=cfg.window_end.hour, minute=cfg.window_end.minute, second=0, microsecond=0)
    return local < end - timedelta(minutes=cfg.last_dial_buffer_min)


def next_window_open(now: datetime, cfg: PacerConfig) -> datetime:
    """The next window_start in IST: later today if it's still early, otherwise tomorrow."""
    local = now.astimezone(IST)
    opens = local.replace(hour=cfg.window_start.hour, minute=cfg.window_start.minute, second=0, microsecond=0)
    return opens if local < opens else opens + timedelta(days=1)


def attempts_remaining(attempts_today: int, cfg: PacerConfig) -> bool:
    return attempts_today < cfg.max_attempts_per_day
