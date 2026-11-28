# INC-2411: VOIZ pacer, Lender A, 24-Nov-2026: RCA, fixes, infra, way forward

Baseline = the code as received (`03e9d52`); `@03e9d52` line refs point there. Fixed code: tag `v1.3`. Evidence: `results/`
(one folder per fix; full tables in `results/after/README.md`). Assumptions **A1–A10** are at the end.

## Part A: Root cause analysis

### A.1 Reproduction

Six scenarios on the original code (`scripts/run_scenarios.py before`): seed 7 ×2 (noise), seed 42, `--replicas 3`,
`--hang-rate 0.05`, `--concurrency 120`, plus an untuned seventh (seed 99, hang 0.1). It reproduces every time: dials/hour
859, 415, 167, 101, 49, then 0 from 13:00. Every run ends with exactly `capacity` unhandled `TimeoutError`s (traceback in
`telephony.py:76 sleep(3600)`, a hung INVITE) and as many rows stuck `in_progress`. Hang 0.05 → dead by 10:59. Noise is large
(seed 7 vs rerun: duplicates 164/96), so no claim rests on one run (A10).

### A.2 Peeling the onion: what each fix unmasked

| Fix (commit) | What it revealed (seed 7) |
|---|---|
| **C1** slot leak (`9afb8c3`) | Dials all day (1.6k → 12.6k). Now visible: **~1,000 dials after 19:00**, duplicates 164 → 3.5k, after-PTP 1.5k, 26k PII lines. |
| **C2/C3** atomic claim (`ba054ca`) | Duplicates, after-PTP, over-cap → 0. But at conc 120 dialing stops at 11:14 with every pending row at 3/3: the racy check had hidden **C4**. |
| **C4/C5** refund + fleet start budget (`99fd0c2`) | 429s 1,014 → 7, burned → 0. Now visible: a worker can wait for a token across 18:50; a dead pod strands rows. |
| **C6** window at dial time (`162884e`) | Out-of-window 1,044 → 0, latest dial 18:50. |
| **C8** runtime (`70e7ff5`, `06f9100`, `3d4f6d0`) | A smoke run of the real `serve()` showed shutdown waiting up to 60 s on the scheduler's sleep; unit tests had missed it. |

### A.3 Symptoms → root causes

| # | Symptom | Root cause | Baseline evidence | Where `@03e9d52` |
|---|---|---|---|---|
| C1 | Dials collapse; a restart buys ~2 h | Hung INVITE → `wait_for` raises `TimeoutError`; only `TelephonyError` is caught, so the slot is never released and the row stays `in_progress`. ~1,000 dials/h × 2% hang ≈ 20 leaks/h: 40 slots last **≈ 2 h**. | 40 unhandled = 40 stuck = capacity | `dispatcher.py:39-58` |
| C2 | Called twice within minutes | Both schedulers `fetch_due` the same rows with no claim; the dispatcher checks, awaits, then marks. In prod, SQS visibility 60 s < a 10-min call re-delivers mid-call (I1). | 96–195 dups/run | `scheduler.py:38-40`, `store.py:77-84`, `dispatcher.py:27-32` |
| C3 | Called right after a PTP | Dispatcher skips only `in_progress`, not `done`, and ignores `next_attempt_at`. | 139–218/run | `dispatcher.py:28` |
| C4 | 3/3 attempts, 0–1 rings | Attempt counted *before* the dial; a 429 ("call NOT placed") burns it. | 169–191 attempts, no CDR | `dispatcher.py:33, 44-49` |
| C5 | 429 storm, high CPU | No pacing (40 slots vs 30 starts/60 s); a 429 is re-queued at once with `next_attempt_at=now`: a hot loop. | 230–497 429s; 19,003 at 120 | `dispatcher.py:44-49` |
| C6 | Calls at 19:20, 19:41 | `hour <= 19` allows 19:00–19:59; checked only at enqueue, so a 300–600 backlog drains late; no tz normalisation. **Masked**: pacer dead before 19:00. The 17:30 restart + ~2 h life fits 19:20/19:41. | 27 at 120; ~1,000 after C1 | `compliance.py:9`, `scheduler.py:34` |
| C7 | PII in a log export | Name, phone, amount logged at INFO on every dial, failure, hang-up. | 1.5k–30k lines | `dispatcher.py:37, 55, 61` |
| C8 | 30+ calls cut at 18:00 | No SIGTERM drain, `stopTimeout=30`, CPU scale-in; a killed task's rows stay `in_progress`. | code/TF review | `main.py:20-33`, `main.tf:116, 153-177` |
| I2–I8 | Health green; RDS public; region; log bill | Health check `exit 0`; RDS public, SG `0.0.0.0/0`; all in **us-east-1**; logs: no retention, no KMS, full PII. | TF review | `main.tf:125, 38, 58, 15, 68-70` |

### A.4 Claims in INCIDENT.md that are wrong or misleading

1. **"Nothing is stuck in the DB."** Wrong: 40 rows are `in_progress`, one per leaked slot.
2. **"The queue is full"** read as demand: every worker is blocked in `slots.acquire()`; depth stays 500–690 after dialing stops.
3. **"Restart fixed it for 2 h."** It frees the leaked slots, which leak again at the same rate. The 2 h is a clock.
4. **"GLM p95 rose at 10:30."** Red herring: the pacer never calls the LLM, and the collapse began ~09:00.
5. **"Bump `max_concurrency` to 120."** At 120 the baseline gets 3.6× the dials but **54× the 429s**, 569 duplicates, 27
   out-of-window calls; 113 slots still leak. The trunk has 40 channels. On the fixed code it adds +13% (C.3).
6. **"CPU was high, so scaling 2 → 6 was right."** The CPU was the 429 hot loop; each task added 40 phantom channels and a scheduler.
7. **"Calls only 08:00–19:00."** The code allowed 19:59 and never checked the window at dial time.

### A.5 Issues nobody reported

| Issue | Where `@03e9d52` | Fixed |
|---|---|---|
| 3 retryable outcomes close a borrower `done` **for good**; `attempts` never resets daily | `dispatcher.py:63-68` | `70e7ff5` |
| `SlotPool.release()` can exceed capacity; notifies via a fire-and-forget task | `slots.py:21-23` | `a363775` |
| `fetch_due` compares ISO **strings**: a UTC-written retry looks due 5.5 h early | `store.py:80-82` | `70e7ff5` |
| A cancelled dial leaves the row `in_progress`; SQS keeps messages 4 days, no DLQ | `dispatcher.py:39-61`, `main.tf:26` | `06f9100`, `b11a453` |
| Plaintext DB password and vendor key (TF, env, `.env`); IAM `*:*`; `python:latest` as root, `COPY . .` ships `.env` | `main.tf:57, 85-96`, `Dockerfile` | `3dbd8de`, `12f958d` |

## Part B: Code fixes

### B.1 Options and trade-offs (several pods on AWS)

| Issue | Candidates | Decision and why |
|---|---|---|
| **C2/C3: who may dial this borrower now** | (a) In-memory in-flight set: one pod only. (b) `SELECT … FOR UPDATE`: correct, more code, longer lock. (c) **One conditional `UPDATE … WHERE status='pending' AND next_attempt_at<=now AND attempts_today<cap RETURNING *`** at dial time. (d) Scheduler lease + `queued` status: needs expiry and recovery. | **(c)** `store.py:128-145`. The DB decides, not the queue. At READ COMMITTED Postgres re-checks the WHERE after the first commit, so the loser gets 0 rows. Covers duplicate schedulers, SQS re-delivery and stale items in one place. |
| **C4/C5: ≤ 30 starts/60 s per trunk across N pods** | (a) Per-pod 30/N: N changes with deploys and failures. (b) In-process lock: one pod. (c) **DB token table**: 28 tokens, each reusable after 60 s + 20 s guard, taken right before the dial. (d) AIMD / Redis: adapts, can stall. | **(c)** `store.py:157-180`. 25 tokens with no guard still gave 11–15 429s; measured token-to-vendor lag of 2–7 s, so a guard fixes it, a lower budget doesn't. A 429 **refunds** the attempt; retry in 60–120 s, jittered (A2). |
| **C8: rows of a pod that died** | (a) Per-row lease renewed through 10-min calls. (b) **Pod heartbeat (30 s) + `claimed_by`; any pod sweeps rows whose owner is silent > 120 s.** (c) Nightly job: too late. | **(b)** `recovery.py`. Retry at +30 min, so a slow but alive pod finishes first. |

Other fixes. **C1**: one `finally` releases the slot once per acquire; a hung INVITE is a retryable, counted `timeout`.
**C6**: `within_calling_window` = legal `[08:00, 19:00)` in IST whatever the tz; `can_start_call` adds a 10-min buffer (A1),
checked at enqueue, before the claim and **again after the token wait**. **C7**: logs carry id, attempt and outcome only; a
`RedactingFormatter` masks any mobile number left, tracebacks included. **Shutdown**: see C.2. `/health` fails on leaked slots,
a dead task or a stale DB heartbeat.

### B.2 Regression tests

6 tests before, none on the dispatcher; now **46, green ×5 runs**. Every new test was committed **red before its fix**
(`80751e0`, `fd9a6d2`, `9fb52d0`, `248e497`, `23b510f`); on `03e9d52` they give 28 failures + 2 import errors. They drive the
real `MockTelephony` and `Scheduler`: C1 (3), C2/C3 incl. **two real scheduler replicas** (5), C4/C5 incl. **two pods sharing
one budget** (5), C6 window edges and the token-wait cutoff (8), C7 (2), C8 drain/recovery/health/UTC/daily reset (17).
Limits: timing tests can flake under heavy load; multi-pod = in-process pods, not real ones; SIGTERM tested via SIGINT on Windows.

### B.3 Before → after (all fixes, `results/after/`)

| metric | seed 7 | seed 42 | replicas 3 | hang 0.05 | conc 120 | **untuned** seed 99, hang 0.1 |
|---|---:|---:|---:|---:|---:|---:|
| dials placed | 1591→10571 | 1862→10709 | 1603→10470 | 601→9995 | 5654→12163 | 427→8702 |
| PTP borrowers | 161→1251 | 201→1287 | 165→1229 | 63→1167 | 615→1354 | 53→983 |
| never dialed /8000 | 7315→**0** | 7302→**0** | 7400→**0** | 7600→**0** | 4598→1 | 7742→**0** |
| vendor 429s | 352→8 | 230→0 | 375→0 | 390→0 | 19003→174 | 259→1 |
| stuck / unhandled | 40/40→**0/0** | 40/40→**0/0** | 40/40→**0/0** | 40/40→**0/0** | 113/119→**0/0** | 40/40→**0/0** |
| dups / after PTP | 164/139→**0/0** | 128/218→**0/0** | 195/160→**0/0** | 51/24→**0/0** | 569/317→**0/0** | 17/18→**0/0** |
| over cap / out of window | 39/0→**0/0** | 284/0→**0/0** | 0/0→0/0 | 0/0→0/0 | 369/27→**0/0** | 0/0→0/0 |
| burned / PII lines | 191/3494→**0/0** | 169/3914→**0/0** | 182/3541→**0/0** | 174/1552→**0/0** | 2438/30191→**0/0** | 187/1073→**0/0** |

Every harm metric is 0 in all 7 scenarios (seed 7 rerun in `results/after/`). Latest dial 18:49–18:50 everywhere. Residual 429s:
v1.0 and HEAD re-run back-to-back give the same range, so it is event-loop lag at 1200×, not code; each is refunded.

## Part C: Infra and cloud

### C.1 How the infrastructure amplified the outage

The 429 hot loop raised CPU, so **CPU target tracking** went 2 → 6 tasks, each with its own scheduler and `MAX_CONCURRENCY=40`:
240 local "channels" for 40 real ones, so more 429s, CPU and duplicates. **SQS visibility 60 s** < 600 s calls re-delivered
mid-call. **Scale-in** at 18:00 with `stopTimeout=30` and no SIGTERM handler cut 30+ calls and stranded rows. The **`exit 0`
health check** kept a fully leaked pacer in service, and **nothing alarmed**.

### C.2 What I changed (priority order) and what comes next

| Pri | Change (commit) |
|---|---|
| P1 | **Stop amplifying** (`b11a453`): autoscaling removed; fixed `2 pods × 20 slots`, TF precondition `≤ 40 trunk channels`; SQS visibility 900 s (precondition), retention 1 h, DLQ after 5; `stopTimeout=120` with a 100 s app drain; deploys `min 50 / max 100 %` (never a 3rd pod); circuit breaker + rollback; real health check; no `FARGATE_SPOT`. |
| P2 | **Security and residency** (`3dbd8de`, `f905100`): `ap-south-1` enforced, DR backups in `ap-south-2`; RDS private, Multi-AZ, KMS, IAM auth, RDS-managed secret, 14-day backups, deletion protection; SG task → DB only; separate least-privilege task/execution roles; vendor key in Secrets Manager; private subnets; logs 180 d + KMS; `.env` out of git. **Rotate the vendor key and DB password now**: they are in git history and the 24-Nov image, and removing them from HEAD revokes nothing. |
| P3 | **Container** (`12f958d`): pinned `python:3.13.5-slim-bookworm`, build fails if `Asia/Kolkata` won't load, uid 10001, read-only root, only `pacer/` copied, allow-list `.dockerignore`. **Alarms** (C.4). |

checkov: 31 failed → 0 (11 skips justified inline), yet it flagged **none** of the P1 amplifiers. `terraform validate` passes.
**Next:** remote state bucket, image digest pinning, VPC endpoints, sandbox `plan`, console test of the metric-math alarms, a
fleet-wide **channel** lease in the DB (removes the `pods × slots ≤ 40` coupling).

**Safe shutdown.** On SIGTERM a pod stops scheduling and claiming, gives back borrowers claimed but not yet dialed (attempt
refunded), lets live calls finish for 100 s, then records the rest as `interrupted` (counted, retried after backoff); keeps
heartbeating so nobody "recovers" its live calls; a SIGKILL leftover is swept by the other pods after 120 s. A 10-min call can't
fit Fargate's 120 s cap, so: (a) **drain + calling-hours deploy freeze** (chosen now: no call is in flight outside 08:00–19:00);
(b) **ECS task scale-in protection**, set while a pod has live calls, makes scale-in and deploys wait up to 48 h: the right
end state, but it needs a "stop claiming" signal per deploy and `max_percent > 100`, i.e. a 3rd pod, which is only safe once
channels are a fleet-wide lease; (c) a longer `stopTimeout`: not possible on Fargate. Plan: (a) today, (b) with channel leases.

### C.3 Scaling decision: 40 channels vs 30 starts/min

By Little's Law, starts/min ≤ min(channels ÷ W, start budget). The mock's mix gives W ≈ 2.05 min per call (A8), so 40 channels
carry **≈ 19.5/min**, just under my budget (28 per 80 s ≈ 21/min) and the vendor's 30. Fixed code: 40 slots → 10.5–10.8k dials,
0–8 429s, channel-bound; 120 slots → 12.2k (**+13%**), 174 429s, start-bound. **Decision: fixed 2 × 20, no autoscaling.** 120
needs 80 unlicensed channels for +13%. More throughput = more trunk, not more tasks (D.3). If autoscaling returns, the signal is
due-backlog per free trunk channel, capped by trunk capacity, never CPU.

### C.4 CloudWatch alarms (in `infra/main.tf`, SNS → on-call)

The incident started at 08:00 (duplicates, 429s and PII from the first minute). Times assume these alarms and the log lines of
this fix existed on 24-Nov.

| Alarm | Metric / threshold | Would page on 24-Nov | Why |
|---|---|---|---|
| `vendor-429-storm` | `RateLimited` > 30 / 5 min | **~08:05** (est.: 40 workers vs 30 starts/min, each 429 re-queued at once) | First visible sign of an unpaced dialer, before the CPU spike. |
| `pii-in-logs` | lines with `phone=` or the `<phone>` mask > 0 / 5 min | **08:05** (every dial line had `phone=`) | DPDP: a code path logs a number. |
| `dials-stalled` | `DialsPlaced` < 1 per 5 min × 2, 08:30–18:30 IST | 10 min after dialing stops | Health was green while the pacer was dead. |
| `dial-outside-calling-window` | `DialsPlaced` > 0 in any 5 min outside 08:00–19:00 IST | **by 19:05** at the first late dial | 19:20/19:41 were found by a lender CDR audit. Regulatory. |
| `dial-queue-not-draining` | SQS `ApproximateAgeOfOldestMessage` > 900 s for 15 min | ~30 min after the slots fill | "Queue full, barely dialing." |

Also in the TF (warning level): tasks < 2, dead-pod recoveries, calls cut at shutdown, DLQ, hung-INVITE rate, ERROR lines, DB CPU/storage.

### C.5 Monthly AWS cost (ap-south-1, on-demand, approximate)

Method: units × 730 h × list price (Fargate $0.0425/vCPU-h + $0.0047/GB-h; RDS t4g.small $0.042/h, r7g.large $0.27/h per AZ; NAT
$0.056/h; logs $0.70/GB; metric $0.30; alarm $0.10), at **₹85/USD** (assumption). Verify in the AWS Pricing Calculator (±20%).
Telephony and the agent's LLM/ASR/TTS are outside this bill and far larger (A9).

| Item | 1 lender today (~11k dials/day) | 50 lenders, 5 lakh dials/day |
|---|---|---|
| Fargate | 2 × (0.25 vCPU, 0.5 GB) ≈ $19 | 8 × (1 vCPU, 2 GB) ≈ $300; DR at 0 tasks |
| RDS Multi-AZ + storage + backups | t4g.small, 20 GB, DR copy ≈ $72 | r7g.large, 200 GB ≈ $450 + DR replica ≈ $250 → $700 |
| Networking | 1 NAT ≈ $41 | 2 NAT + 6 endpoints × 2 AZ ≈ $185 |
| CloudWatch | 0.15 GB/mo, 7 metrics, 14 alarms ≈ $5 | ~10 GB/mo, 400 metrics, 250 alarms ≈ $165 |
| SQS, KMS, Secrets, ECR | ≈ $6 | 46 M requests, per-lender keys ≈ $100 |
| **Total** | **≈ $145 ≈ ₹12,300/mo (~₹0.04/dial)** | **≈ $1.5k ≈ ₹1.3 lakh/mo (~₹0.009/dial)** |

## Part D: Way forward (50 lenders, 5 lakh dials/day)

### D.1 What breaks first (priority order)

1. **The trunk.** One trunk ≈ 11k/day. 5 lakh over 650 min = **769 starts/min**, L = λW ≈ **1,580 concurrent channels**: ~40
   trunks of 40 channels. Tokens and channel leases must be keyed by `trunk_id`.
2. **Channels counted per pod** only works with a fixed pod count: needs a fleet-wide channel lease per trunk, expiring with the heartbeat.
3. **Tenant fairness and policy.** One lender's backlog must not starve others: weighted fair share; per-lender window, buffer,
   cap, holidays, DND; `lender_id` + row-level security everywhere; per-lender metrics.
4. **The same borrower across lenders**: a phone with 3 lenders could get 9 calls/day; needs a per-phone daily cap across tenants.
5. **The DB as coordinator**: ~6 writes/dial ≈ 80–150/s, fine on r7g.large; then partition by lender, then Redis.
6. **Hung INVITEs** hold a channel 600 s (untuned −18%): need vendor answer webhooks, a 45–60 s setup timeout, SIP CANCEL.

### D.2 Target architecture

```
ap-south-1 (Mumbai)                                                   ap-south-2 (Hyderabad), DR
 RDS Postgres Multi-AZ, private, IAM auth, per-lender KMS  ======>    cross-region replica (RPO ~s)
   borrowers(lender_id, RLS) | lender_policy | phone_daily_caps       ECS service at 0 tasks (RTO ~30 min)
   trunk_tokens(trunk_id) | channel_leases(trunk_id) | pods
        ^ atomic claim / token / lease (conditional UPDATE)
 ECS Fargate pacer: N stateless pods, private subnets, 2+ AZs
   scheduler: weighted fair share per lender -> SQS (hints only)
   dispatcher: claim -> channel lease -> start token -> dial  ---->  vendor trunks 1..T
 CloudWatch EMF metrics {lender, trunk} -> alarms -> on-call  <----  CDR / answer webhooks
```

Shared state lives only in Postgres; pods are stateless, SQS holds hints. Isolation = `lender_id` + RLS, per-lender policy,
secrets (trunk credentials, caller ID), KMS keys and metrics.

### D.3 Ops asks for 2×: the binding constraint

One trunk today: λ ≈ 16–19.5/min, **channel-bound** (λ = 40 ÷ W). 80 channels on the same trunk hit the **start limit** at 30
(+45% at best; +13% measured at 120). A shorter setup timeout cuts W ~10%. Only a **second trunk** + per-`trunk_id` limiter gives
2 × 19.5 ≈ 39/min. So 2× is procurement (a second trunk, or 30/min **and** 80 channels raised), not `max_concurrency`. Demand
exists: ~5.9k borrowers still pending at day end, all dialed at least once.

### D.4 Plan

**2 weeks (restart Lender A):** port claim/token/heartbeat SQL to Postgres and run the multi-pod tests on it (3 pods, `kill -9`,
SIGTERM); sandbox `plan` + alarm test; rotate credentials; sign-off on A1–A3; restart at ~50% pace with alarms, full after 2 clean
days. **Next quarter:** per-trunk tokens and leases, lender policy + fair share, cross-lender phone cap, vendor webhooks, task
scale-in protection, DR replica + game day, CI gates (pytest, checkov, hadolint, plan), a 5-lakh/day load test.

### D.5 Open questions for the lender and compliance

1. Does 08:00–19:00 mean call *start* or *end*? Is an 18:50 last start OK? Sundays and holidays?
2. Do a 429, a hung INVITE with no ring, or a mid-call cut count toward 3/day? Is the cap per loan, borrower or phone, across lenders?
3. After a PTP: no calls until the promised date? Minimum gap between retries (I use 30/60 min)?
4. Are DR copies in ap-south-2 acceptable? 180-day logs (CERT-In) vs DPDP minimisation: is the borrower id in logs OK?
5. Can the vendor add a trunk, raise 30 starts/min, and send answer webhooks?

## Assumptions

**A1** Window = call **start** in `[08:00, 19:00)` IST; no new dials after 18:50 (decision time; the vendor CDR may show 18:50:0x).  
**A2** An attempt counts once an INVITE is sent (timeout, 503, cut-off); a 429 or a no-call shutdown is refunded.  
**A3** The cap is per IST day (lazy reset), no multi-day cap; a PTP closes the borrower for the campaign.  
**A4** The pacer is the only user of one 40-channel trunk (30 starts per rolling 60 s). The mock doesn't model the channel cap, so the baseline at 120 understates the harm.  
**A5** Postgres at READ COMMITTED, so a conditional `UPDATE … RETURNING` is an atomic claim (SQLite stands in).  
**A6** SQS carries hints only; the DB claim is authoritative, so at-least-once delivery is safe.  
**A7** Borrowers are in India (IST). Synthetic data treated as real: raw logs stay local, only redacted excerpts are committed.  
**A8** W ≈ 2.05 min from the mock's mix (40% connected × ~4 min, 45% no-answer × ~37 s, 2% hung × 600 s); measure from CDRs.  
**A9** The pacer only signals the vendor API; media and LLM run elsewhere. List prices, no free tier or savings plans.  
**A10** The sim runs real time at 1200× on Windows (5–15 ms per sleep), so throughput reads low and noisy; before and after ran on the same machine.
