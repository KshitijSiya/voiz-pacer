"""Runtime configuration for the VOIZ campaign pacer.

Values mirror the production config for Lender A's collections campaign
(lender name anonymised). Override via sim/run_campaign.py CLI flags.
"""
from dataclasses import dataclass, field
from datetime import time


@dataclass
class PacerConfig:
    # --- capacity ---
    max_concurrency: int = 40          # SIP channels licensed on the trunk
    workers: int = 40                  # dispatcher coroutines
    scheduler_replicas: int = 2        # HA: two pacer pods run the scheduler loop

    # --- scheduler ---
    scheduler_tick_s: int = 60         # sim seconds between scheduler ticks
    batch_size: int = 200              # borrowers fetched per tick
    queue_high_watermark: int = 300    # stop enqueueing above this backlog

    # --- dialing ---
    dial_timeout_s: int = 600          # hard cap on a single call (setup + conversation)

    # --- vendor pacing: one budget for the whole fleet, enforced in the DB ---
    dial_starts_per_window: int = 28   # vendor allows 30 / 60 s per trunk; 2 spare
    dial_start_window_s: int = 60
    dial_start_guard_s: int = 20       # a token is reused only after window + guard, so lag between taking it
                                       # and the vendor counting the start can't put two uses in one vendor window
                                       # (sim on Windows: up to ~19 s = one timer tick at 1200x; prod: ~1-2 s)
    rate_limit_backoff_s: int = 60     # after a 429 the borrower retries in 60-120 s (jittered)

    # --- compliance (RBI Fair Practices Code / recovery-agent norms) ---
    window_start: time = time(8, 0)
    window_end: time = time(19, 0)     # exclusive: last legal start is 18:59:59
    last_dial_buffer_min: int = 10     # no new dials after 18:50 so calls end near 19:00 (assumption, D-002)
    max_attempts_per_day: int = 3

    # --- retry ---
    retry_base_minutes: int = 30

    # --- lifecycle (multi-pod) ---
    drain_timeout_s: int = 100         # after SIGTERM; Fargate SIGKILLs at stopTimeout (max 120 s)
    heartbeat_s: int = 30              # pod liveness row in the DB, also the recovery sweep period
    pod_dead_after_s: int = 120        # no heartbeat for this long = pod is gone, its rows are recovered

    lender_id: str = "LENDER_A"
    extra: dict = field(default_factory=dict)
