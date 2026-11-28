# INC-2411: VOIZ pacer, Lender A, 24-Nov-2026: RCA, fixes, infra, way forward

Baseline = the code as received (`03e9d52`); `@03e9d52` line refs point there. Fixed code: tag `v1.2`. Evidence: `results/`
(one folder per fix, final table in `results/after/`). Assumptions **A1–A10** are at the end.

## Part A: Root cause analysis

### A.1 Reproduction

Six fixed scenarios on the original code (`scripts/run_scenarios.py before`): seed 7 ×2 (noise), seed 42, `--replicas 3`,
`--hang-rate 0.05`, `--concurrency 120`, plus an untuned seventh added at P5 (seed 99, hang 0.1). It reproduces every time:
dials/hour 859, 415, 167, 101, 49, then 0 from 13:00. Every run ends with exactly `capacity` unhandled `TimeoutError`s
(traceback in `telephony.py:76 sleep(3600)`, a hung INVITE) and as many rows stuck `in_progress`. Dose response: hang 0.05 →
dead by 10:59. Noise is large (seed 7 vs rerun: duplicates 164/96), so no claim rests on one run (A10).

### A.2 Peeling the onion: what each fix unmasked

The slot leak killed the pacer by mid-morning and hid the rest. I fixed one layer at a time, re-running every scenario
(`results/after_<fix>/`).

| Fix (commit) | What it revealed (seed 7 unless noted) |
|---|---|
| **C1** slot leak (`9afb8c3`) | Dials all day (1.6k → 12.6k). Now visible: **~1,000 dials after 19:00**, duplicates 164 → 3.5k, after-PTP → 1.5k, 1.7k over the cap, 26k PII lines, 429s ×2. |
| **C2/C3** atomic claim (`ba054ca`) | Duplicates, after-PTP, over-cap → 0. But **C4 now locks borrowers out**: at conc 120 dialing stops at 11:14 with all 6,239 pending rows at 3/3 attempts and 5,521 never dialed. The racy check had been hiding the cap. |
| **C4/C5** refund + fleet start budget (`99fd0c2`) | 429s 1,014 → 7, burned → 0. Now visible: a worker can wait for a token across 18:50, and a dead pod strands claimed rows. |
| **C6** window at dial time (`162884e`) | Out-of-window 1,044 → 0, latest dial 18:50. What's left is lifecycle (C8). |
| **C8** runtime (`70e7ff5`, `06f9100`, `3d4f6d0`) | A smoke run of the real `serve()` showed that shutdown waited up to 60 s on the scheduler's sleep. The unit tests had missed it. |

### A.3 Symptoms → root causes

| # | Symptom | Root cause | Baseline evidence | Where `@03e9d52` |
|---|---|---|---|---|
| C1 | Dials collapse; a restart buys ~2 h | A hung INVITE → `wait_for` raises `TimeoutError`, but only `TelephonyError` is caught, so the slot is never released and the row stays `in_progress`. ~1,000 dials/h × 2% hang ≈ 20 leaks/h, so 40 slots last **≈ 2 h**, the "recovered for 2 hours". | 40 unhandled = 40 stuck = capacity | `dispatcher.py:39-58` |
| C2 | Called twice within minutes | Both schedulers `fetch_due` the same rows with no claim. The dispatcher checks, awaits, then marks (check-then-act). In prod, SQS visibility 60 s < a 10-min call re-delivers mid-call (I1). | 96–195 duplicates/run | `scheduler.py:38-40`, `store.py:77-84`, `dispatcher.py:27-32` |
| C3 | Called right after a PTP | The dispatcher skips only `in_progress`, not `done`, and ignores `next_attempt_at` (stale queue items). | 139–218/run | `dispatcher.py:28` |
| C4 | 3/3 attempts, 0–1 rings | The attempt is counted *before* the dial. A 429 ("call NOT placed") burns it. | 169–191 attempts with no CDR | `dispatcher.py:33, 44-49` |
| C5 | 429 storm, high CPU | No pacing (40 slots vs 30 starts/60 s). A 429 is re-queued at once with `next_attempt_at=now`, a hot loop. | 230–497 429s; 19,003 at 120 | `dispatcher.py:44-49` |
| C6 | Calls at 19:20, 19:41 | `hour <= 19` allows 19:00–19:59. Checked only at enqueue, so a 300–600 backlog drains late. No tz normalisation. **Masked** because the pacer is dead before 19:00. The 17:30 restart plus a ~2 h life fits 19:20/19:41. | 27 at 120; ~1,000 after C1 | `compliance.py:9`, `scheduler.py:34` |
| C7 | PII in a log export | Name, phone number and amount logged at INFO on every dial, failure and hang-up. | 1.5k–30k lines with numbers | `dispatcher.py:37, 55, 61` |
| C8 | 30+ calls cut at 18:00 | No SIGTERM handling or drain, `stopTimeout=30`, CPU scale-in; a killed task's rows stay `in_progress`. | code/TF review | `main.py:20-33`, `main.tf:116, 153-177` |
| I2–I8 | Health green; RDS public; region?; log bill | Health check is `exit 0`. RDS `publicly_accessible`, SG `0.0.0.0/0`. Everything in **us-east-1** (data outside India). Logs: no retention, no KMS, full PII. | TF review | `main.tf:125, 38, 58, 15, 68-70` |

### A.4 Claims in INCIDENT.md that are wrong or misleading

1. **"Nothing is stuck in the DB."** Wrong: 40 rows are `in_progress`, one per leaked slot.
2. **"The queue is full"** read as demand: every worker is blocked in `slots.acquire()`; depth stays 500–690 after dialing stops.
3. **"Restart fixed it for 2 h."** It frees the leaked slots, which leak again at the same rate. The 2 h is a clock.
4. **"GLM p95 rose at 10:30. Is the LLM slowing calls?"** A red herring. The pacer never calls the LLM, and the collapse began ~09:00.
5. **"Bump `max_concurrency` to 120."** Wrong. The trunk has 40 channels and the vendor allows 30 starts/min. At 120 the baseline places 3.6× the dials but gets **54× the 429s**, 569 duplicates, 369 over the cap, 27 out-of-window calls, and 113 slots still leak. On the fixed code it adds +13% (C.3).
6. **"CPU was high, so scaling 2 → 6 was right."** The CPU was the 429 hot loop, and each task added 40 phantom channels and a scheduler (C.1). The TF allowed **20** tasks.
7. **"Calls only 08:00–19:00."** The code allowed 19:59 and never checked the window at dial time.

### A.5 Issues nobody reported

| Issue | Where `@03e9d52` | Fixed |
|---|---|---|
| A borrower with 3 retryable outcomes is closed `done` **for good**; nothing resets `attempts` daily | `dispatcher.py:63-68` | `70e7ff5` |
| `SlotPool.release()` can exceed capacity; it notifies through a fire-and-forget task | `slots.py:21-23` | `a363775` |
| `fetch_due` compares ISO **strings**: a UTC-written retry looks due 5.5 h early | `store.py:80-82` | `70e7ff5` |
| A cancelled dial leaves the row `in_progress`; SQS keeps messages 4 days, no DLQ | `dispatcher.py:39-61`, `main.tf:26` | `06f9100`, `b11a453` |
| Plaintext DB password (TF, env, `.env`); IAM `*:*`; `python:latest` as root, `COPY . .` ships `.env` | `main.tf:57, 85-96`, `Dockerfile` | `3dbd8de`, `12f958d` |

## Part B: Code fixes

### B.1 Options and trade-offs (several pods on AWS)

| Issue | Candidates | Decision and why |
|---|---|---|
| **C2/C3: who may dial this borrower now** | (a) In-memory in-flight set: one pod only. (b) `SELECT … FOR UPDATE`: correct, more code, longer lock. (c) **One conditional `UPDATE … WHERE status='pending' AND next_attempt_at<=now AND attempts_today<cap RETURNING *`** at dial time. (d) Scheduler lease + `queued` status: needs expiry and recovery. | **(c)** `store.py:128-145`. The DB decides, not the queue. At READ COMMITTED Postgres re-checks the WHERE after the first commit, so the loser gets 0 rows. Covers duplicate schedulers, SQS re-delivery and stale items in one place. |
| **C4/C5: ≤ 30 starts/60 s per trunk across N pods** | (a) Per-pod 30/N: N changes with deploys and failures. (b) In-process lock: one pod. (c) **DB token table**: 28 tokens, each reusable after 60 s + 20 s guard, taken right before the dial. (d) AIMD cool-down / Redis: adapts, can stall. | **(c)** `store.py:157-180`. My first try (25 tokens, no guard) still gave 11–15 429s. I measured why: token-to-vendor lag varies 2–7 s, so a guard fixes it, a lower budget doesn't. A 429 **refunds** the attempt, retry in 60–120 s jittered (A2). |
| **C8: rows of a pod that died** | (a) Per-row lease: must be renewed through token waits and 10-min calls. (b) **Pod heartbeat (30 s) + `claimed_by`; any pod sweeps rows whose owner is silent > 120 s.** (c) Nightly job: too late. | **(b)** `recovery.py`. Retry at +30 min, so a slow but alive pod finishes first. |

Other fixes. **C1**: one `finally` releases the slot once per acquire; a hung INVITE is a retryable, counted `timeout`.
**C6**: `within_calling_window` = legal `[08:00, 19:00)` in IST whatever the tz; `can_start_call` adds a 10-min buffer (A1);
checked at enqueue, before the claim and **again after the token wait** (refund, retry 08:00). **C7**: logs carry id, attempt and
outcome only, and a `RedactingFormatter` masks any mobile number left, tracebacks included. **Shutdown**: SIGTERM → scheduler
cancelled, no new work, claimed-not-dialed rows given back, live calls get 100 s, then `interrupted`. `/health` fails on leaked
slots, a dead task or a stale DB heartbeat.

### B.2 Regression tests

There were 6 tests and none touched the dispatcher. Now there are **46, green ×5 runs**. Every new one was committed **red
before its fix** (`80751e0`, `fd9a6d2`, `9fb52d0`, `248e497`, `23b510f`). They check business rules and drive the real
`MockTelephony` and `Scheduler`.

| Area | n | Proves |
|---|---:|---|
| C1 | 3 | A hung INVITE frees the slot and schedules a retry; the pacer survives more hangs than it has slots. |
| C2/C3 | 5 | Duplicate items and **two real scheduler replicas** dial once; closed, backed-off and capped borrowers are skipped. |
| C4/C5 | 5 | A 429 burns no attempt and isn't hot-looped; starts stay under the limit; **two pods share one budget**. |
| C6 | 8 | 19:00 is excluded and 08:00 included, in IST whatever the tz; nothing new after 18:50; a cutoff during the token wait → 08:00. |
| C7 | 2 | No name, phone or amount in logs; numbers masked in messages and tracebacks. |
| C8 | 17 | Drain, cut-off, give-back, dead-pod recovery, health, UTC timestamps, daily reset, slot over-release, `serve()` stops < 10 s. |

Limits: timing tests can flake under heavy machine load; multi-pod = a 2-pod test + a 3-pod scratch harness, not real pods;
SIGTERM is tested via SIGINT on Windows (same handler).

### B.3 Before → after (all fixes, `results/after/`)

| metric | seed7 | rerun | seed42 | replicas3 | hang .05 | conc 120 | **untuned** |
|---|---:|---:|---:|---:|---:|---:|---:|
| dials placed | 1591→10571 | 1590→10795 | 1862→10709 | 1603→10470 | 601→9995 | 5654→12163 | 427→8702 |
| PTP borrowers | 161→1251 | 179→1265 | 201→1287 | 165→1229 | 63→1167 | 615→1354 | 53→983 |
| never dialed /8000 | 7315→**0** | 7325→**0** | 7302→**0** | 7400→**0** | 7600→**0** | 4598→1 | 7742→**0** |
| vendor 429s | 352→8 | 497→1 | 230→0 | 375→0 | 390→0 | 19003→174 | 259→1 |
| stuck / unhandled | 40/40→**0/0** | 40/40→**0/0** | 40/40→**0/0** | 40/40→**0/0** | 40/40→**0/0** | 113/119→**0/0** | 40/40→**0/0** |
| dups / after PTP | 164/139→**0/0** | 96/158→**0/0** | 128/218→**0/0** | 195/160→**0/0** | 51/24→**0/0** | 569/317→**0/0** | 17/18→**0/0** |
| over cap / out of window | 39/0→**0/0** | 56/0→**0/0** | 284/0→**0/0** | 0/0→0/0 | 0/0→0/0 | 369/27→**0/0** | 0/0→0/0 |
| latest dial | 12:43→18:50 | 14:17→18:50 | 15:20→18:49 | 12:19→18:49 | 10:59→18:49 | 20:00→18:49 | 10:27→18:49 |
| burned / PII lines | 191/3494→**0/0** | 181/3637→**0/0** | 169/3914→**0/0** | 182/3541→**0/0** | 174/1552→**0/0** | 2438/30191→**0/0** | 187/1073→**0/0** |

Untuned (seed 99, hang 0.1, never used while fixing): dead by 10:27 → ~800 dials/h all day. Every harm metric is 0 in all 7.
The residual 429s looked like a regression against `v1.0`, so I re-ran both back-to-back: same range (conc 120: 123–187 vs
97–131), so it is event-loop lag at 1200×, not code. Each is refunded and harmless. Dials are ~15% below the C1-only run on purpose
(the illegal 18:50–20:00 dials are gone).

## Part C: Infra and cloud

### C.1 How the infrastructure amplified the outage

The 429 hot loop raised CPU, so **CPU target tracking** went 2 → 6 tasks, each with its own scheduler and `MAX_CONCURRENCY=40`:
240 local "channels" for 40 real ones, so more 429s, CPU and duplicates. **SQS visibility 60 s** < 600 s calls re-delivered
mid-call. **Scale-in** at 18:00 with `stopTimeout=30` and no SIGTERM handler cut 30+ calls and stranded rows. The **`exit 0`
health check** kept a fully leaked pacer in service, and **nothing alarmed**.

### C.2 What I changed (priority order) and what comes next

| Pri | Change (commit) |
|---|---|
| P1 | **Stop amplifying** (`b11a453`): autoscaling removed; fixed `2 pods × 20 slots` with a TF precondition `≤ 40 trunk channels`; SQS visibility 900 s (600 call + 120 stop + margin, precondition), retention 1 h, DLQ after 5; `stopTimeout=120` (Fargate max) with a 100 s app drain; deploys at `min 50 / max 100 %` so there is never a 3rd pod; circuit breaker with rollback; real health check; no `FARGATE_SPOT`. |
| P2 | **Security and residency** (`3dbd8de`, `f905100`): `ap-south-1` enforced by validation, DR backups in `ap-south-2`; RDS private, Multi-AZ, KMS, IAM auth, RDS-managed secret, 14-day backups, deletion protection; SG task → DB only; separate least-privilege task and execution roles; vendor key in Secrets Manager; private subnets; logs 180 d + KMS; `.env` out of git. |
| P3 | **Container** (`12f958d`): pinned `python:3.13.5-slim-bookworm`, build fails if `Asia/Kolkata` won't load, uid 10001, read-only root, only `pacer/` copied, allow-list `.dockerignore`. **Alarms** (`6a0a1b0`, C.4). |

checkov: 31 failed → 0 (11 skips justified inline), but it flagged **none** of the amplifiers above: input, not the answer.
`terraform validate` passes. **Next:** remote state, digest pinning, VPC endpoints, sandbox `plan`, console test of the 2
metric-math alarms, Linux SIGTERM test, and a fleet-wide **channel** semaphore in the DB (removes the `pods × slots ≤ 40`
coupling). **Drain:** a 10-min call can't fit 120 s, so deploys run outside 08:00–19:00 IST.

### C.3 Scaling decision: 40 channels vs 30 starts/min

By Little's Law, starts/min ≤ min(channels ÷ W, start budget). The mock's outcome mix gives W ≈ 2.05 min per call (A8), so 40
channels carry **≈ 19.5/min**. That is just under my budget of 28 per 80 s ≈ 21/min and the vendor's 30. The `--concurrency`
runs on the fixed code:

| slots | dials/day | steady dials/h | 429s | binds |
|---|---:|---:|---:|---|
| 40 | 10.5–10.8k | 940–1,020 | 0–8 | channels |
| 120 | 12.2k (**+13%**) | ~1,120 (18.7/min) | 174 | start budget |

**Decision: 40, fixed 2 × 20, no autoscaling.** 120 slots gives +13% and needs 80 channels that aren't licensed. More throughput
means more trunk, not more tasks (D.3).

### C.4 CloudWatch alarms (in `infra/main.tf`, SNS → on-call)

| Alarm | Metric / threshold | Why |
|---|---|---|
| `dials-stalled` | Log metric `DialsPlaced` < 1 per 15 min × 2, only 08:30–18:30 IST | 24-Nov: ~0 dials by 11:00 with health green. Pages in 30 min. |
| `dial-outside-calling-window` | `DialsPlaced` > 0 in any 5 min outside 08:00–19:00 IST | 19:20/19:41 were found by a lender CDR audit, not by monitoring. Regulatory. |
| `vendor-429-storm` | `RateLimited` > 30 / 5 min | The start budget is broken, or someone else is on the trunk. Comes before the CPU spike. |
| `dial-queue-not-draining` | SQS `ApproximateAgeOfOldestMessage` > 900 s for 15 min | "Queue full, barely dialing." |
| `pii-in-logs` | `PhoneRedacted` (the formatter's mask) > 0 / 5 min | DPDP: a code path logs a number. Masked, but fix it. |

Also in the TF: tasks < 2, dead-pod recoveries, calls cut at shutdown, DLQ, hung-INVITE rate, ERROR lines, DB CPU and storage.

### C.5 Monthly AWS cost (ap-south-1, on-demand, approximate)

Method: units × 730 h × approximate list price (Fargate $0.0425/vCPU-h + $0.0047/GB-h; RDS t4g.small $0.042/h, r7g.large $0.27/h
per AZ; NAT $0.056/h; logs $0.70/GB; metric $0.30; alarm $0.10). **Verify in the AWS Pricing Calculator (±20%).** Telephony and
the voice agent's LLM/ASR/TTS are outside this bill and far larger (A9).

| Item | 1 lender today (~11k dials/day) | 50 lenders, 5 lakh dials/day |
|---|---|---|
| Fargate | 2 × (0.25 vCPU, 0.5 GB) ≈ **$19** | 8 × (1 vCPU, 2 GB) ≈ **$300**; DR at 0 tasks |
| RDS Multi-AZ + storage + backups | t4g.small, 20 GB, DR copy ≈ **$72** | r7g.large, 200 GB ≈ $450 + DR replica ≈ $250 → **$700** |
| Networking | 1 NAT ≈ **$41** | 2 NAT + 6 endpoints × 2 AZ ≈ **$185** |
| CloudWatch | 0.15 GB/mo, 7 metrics, 14 alarms ≈ **$5** | ~10 GB/mo, 50 lenders × 8 metrics, 250 alarms ≈ **$165** |
| SQS, KMS, Secrets, ECR | ≈ **$6** | 46 M requests, per-lender keys and secrets ≈ **$100** |
| **Total** | **≈ $145/mo (~$0.0004/dial)** | **≈ $1.5k/mo (~$0.0001/dial)** |

## Part D: Way forward (50 lenders, 5 lakh dials/day)

### D.1 What breaks first (priority order)

1. **The trunk.** One trunk ≈ 11k/day. 5 lakh over 650 min = **769 starts/min**, so L = λW ≈ **1,580 concurrent channels** and
   ≥ 28 start budgets: ~40 trunks of 40 channels. The tokens and channel leases have to be keyed by `trunk_id`.
2. **Channels counted per pod.** That only works with a fixed pod count. I need a fleet-wide channel lease per trunk in the DB,
   with expiry tied to the heartbeat.
3. **Tenant fairness and policy.** One lender's 1-lakh backlog must not starve the others: weighted fair share in the scheduler,
   per-lender window, buffer, cap, holidays and DND, `lender_id` + row-level security everywhere, per-lender metrics.
4. **The same borrower across lenders.** A number with 3 lenders could get 9 calls a day, so I need a per-phone daily cap across
   tenants (D.5).
5. **The DB as coordinator.** ~6 writes/dial ≈ 80–150/s: fine on r7g.large with good indexes; then partition by lender, then Redis.
6. **Hung INVITEs** hold a channel 600 s (untuned −18%): need vendor answered webhooks, a 45–60 s setup timeout, SIP CANCEL.
7. **Deploys and DR:** blue/green with "stop claiming", a calling-hours freeze; today one region, no tested failover.

### D.2 Target architecture

```
              ap-south-1 (Mumbai), primary                          ap-south-2 (Hyderabad), DR
+---------------------------------------------------------------+   +-------------------------+
| Lender books (SFTP/API, per-lender KMS) -> ingest             |   | RDS cross-region replica|
| RDS Postgres Multi-AZ, private, IAM auth                      |==>| promote on failover     |
|   borrowers(lender_id, RLS) | attempts | lender_policy        |   | (RPO ~ seconds)         |
|   trunk_tokens(trunk_id) | channel_leases(trunk_id) | pods    |   | ECS service at 0 tasks, |
|   phone_daily_caps (cross-lender)                             |   | same TF module          |
|      ^ atomic claim / token / lease (conditional UPDATE)      |   | (RTO ~ 30 min)          |
| ECS Fargate pacer: N stateless pods, private subnets, 2+ AZs  |   +-------------------------+
|   scheduler: weighted fair share per lender -> SQS (hints)    |
|   dispatcher: claim -> channel lease -> start token -> dial   | ------> vendor trunks 1..T
|   SIGTERM drain | heartbeat | /health                         |         (30 starts/min, 40 ch)
| CloudWatch EMF metrics {lender, trunk} -> alarms -> on-call   | <----- CDR / answer webhooks
+---------------------------------------------------------------+
```

Shared state lives only in Postgres; pods are stateless and SQS holds hints. Isolation = `lender_id` + RLS, per-lender policy,
secrets (trunk credentials, caller ID), KMS keys and metrics.

### D.3 Ops asks for 2×: the binding constraint (Little's Law)

One trunk today: λ ≈ 16–19.5/min, channel-bound (λ = 40 ÷ W). The target is ~35–39/min.

| Lever | New ceiling | 2×? |
|---|---|---|
| 80 channels, same trunk | channels 39/min, but the **start limit binds at 30** (28 budget) | No: +45% at best, +13% measured at 120 |
| Shorter W (60 s setup timeout, ring cap) | W 2.05 → ~1.85 min ⇒ +10% | No, and it needs vendor events |
| **Second trunk** + per-`trunk_id` limiter | 2 × 19.5 ≈ 39/min | **Yes** |

The binding constraint is channels now, and the vendor's per-trunk start rate right after. 2× is procurement (a second trunk, or
30/min **and** 80 channels raised) plus a trunk-aware limiter, not `max_concurrency`. The demand exists: ~5.9k borrowers are still
pending at day end, all of them dialed at least once.

### D.4 Plan

**2 weeks (restart Lender A):** port claim/token/heartbeat SQL to Postgres and run the multi-pod tests on it (3 pods, `kill -9`,
SIGTERM); sandbox `plan` + alarm test; sign-off on A1–A3; restart at ~50% pace with alarms, full after 2 clean days; runbooks.
**Next quarter:** per-trunk tokens and leases, lender policy + fair share, cross-lender phone cap, vendor webhooks (setup timeout,
CANCEL), per-lender metrics, DR replica + game day, CI gates (pytest, checkov, hadolint, plan), a 5-lakh/day load test.

### D.5 Open questions for the lender and compliance

1. Does 08:00–19:00 mean call *start* or *end*? Is the 18:50 last start OK? Sundays and holidays?
2. Do a 429, a hung INVITE with no ring, or a mid-call cut count toward 3/day? Is the cap per loan, borrower or phone, and across lenders?
3. After a PTP: no calls until the promised date? What is the minimum gap between retries (I use 30/60 min)?
4. Are DR copies in ap-south-2 acceptable? 180-day logs (CERT-In) against DPDP minimisation: is the borrower id in logs OK?
5. Can the vendor add a second trunk, raise 30 starts/min, and send answered webhooks?

## Assumptions

**A1** Window = call **start** in `[08:00, 19:00)` IST; no new dials after 18:50 so calls end near 19:00.  
**A2** An attempt counts once an INVITE is sent (timeout, 503, cut-off); a 429 or a no-call shutdown is refunded.  
**A3** The cap is per IST day (lazy reset), with no multi-day cap; a PTP closes the borrower for the campaign.  
**A4** The pacer is the only user of one 40-channel trunk (vendor: 30 starts per rolling 60 s). The mock doesn't model the channel cap, so the baseline at 120 understates the harm.  
**A5** Postgres runs at READ COMMITTED, so a conditional `UPDATE … RETURNING` is an atomic claim (SQLite stands in for it).  
**A6** SQS carries hints only; the DB claim is authoritative, so at-least-once delivery is safe.  
**A7** Borrowers are in India (IST). Synthetic data is treated as real: raw logs stay local, only redacted excerpts are committed.  
**A8** W ≈ 2.05 min comes from the mock's mix (40% connected × ~4 min, 45% no-answer × ~37 s, 2% hung × 600 s); measure it from CDRs.  
**A9** The pacer only signals the vendor API; media and LLM run elsewhere. Prices are list, with no free tier or savings plans.  
**A10** The sim runs real time at 1200× on Windows (5–15 ms per sleep), so throughput reads low and noisy; before and after ran on the same machine.
