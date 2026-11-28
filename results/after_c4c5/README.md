# After C1 + C2/C3 + C4/C5 (429 refund + fleet-wide start budget)

Reproduce: `python scripts/run_scenarios.py after_c4c5`. This is an intermediate snapshot, compared against [after_c2c3](../after_c2c3/README.md).

| metric (after C2/C3 → after C4/C5) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| vendor_429s | 1014 → **7** | 1698 → **0** | 1108 → **0** | 1684 → **0** | 685 → **0** | 19947 → **53** |
| attempts_burned_without_dial | 803 → **0** | 1253 → **1** | 827 → **6** | 1419 → **3** | 437 → **3** | 7525 → **68** |
| dials_placed | 12518 → 12026 | 12568 → 12181 | 12474 → 12135 | 12428 → 11864 | 11319 → 11172 | 3438 → 13544 |
| reached_rpc | 4438 → 4261 | 4466 → 4301 | 4426 → 4278 | 4409 → 4187 | 3928 → 3877 | 1223 → 4703 |
| ptp_borrowers | 1490 → 1360 | 1525 → 1435 | 1465 → 1360 | 1467 → 1370 | 1293 → 1303 | 406 → 1539 |
| never_dialed | 33 → 0 | 112 → 0 | 56 → 0 | 34 → 0 | 105 → 0 | 5475 → 0 |
| dup / after-PTP / over-cap | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 | 0 / 0 / 0 |
| out_of_window_dials | 1044 → 1044 | 1043 → 1012 | 1029 → 1033 | 1017 → 998 | 929 → 934 | 0 → 1144 |
| stuck_in_progress | 37 → 40 | 40 → 40 | 36 → 40 | 35 → 40 | 34 → 39 | 0 → 120 |

### Several dispatcher pods on one trunk

`--replicas` in the sim adds scheduler copies only; there is still one dispatcher. To test the shared budget I ran full days with **3 dispatcher pods**. Each pod had its own slot pool and workers, and all three shared one DB, one queue and one vendor trunk. This used a local harness built from the same classes; `sim/run_campaign.py` was not changed.

| 3 pods × slots per pod | dials | 429s | worst 60 s on vendor clock | burned | dup / after-PTP / over-cap |
|---|---:|---:|---:|---:|---|
| 3 × 14 (≈ 40 channels total) | 12113 | 4 | 30 | 1 | 0 / 0 / 0 |
| 3 × 40 (120 channels, the "each task thinks it owns 40" case) | 13314 | 98 | 30 | 72 | 0 / 0 / 0 |

## What this shows

- **C4 is fixed: a 429 no longer uses up an attempt.** Attempts burned without a dial go from 800–1400 to 0–6 at defaults. The remaining handful, and the 68–90 at 120 workers, are all borrowers still `in_progress` with an open attempt row when the sim stops at 20:00. I checked that with a spy run. They are workers that were waiting for a start token or were mid-dial. That is the shutdown issue (C8), not a 429 using up an attempt.
- **C5 is fixed: 429s fall from about 1000–1700 per day to 0–7,** including with 3 pods. A 429 that still happens refunds the attempt and retries 60–120 s later with jitter. The borrower is no longer put straight back on the queue.
- **The budget holds across pods.** With 3 pods the vendor never sees more than 30 starts in any 60 s. That is the vendor's limit, and it is enforced by rejecting anything above it. The 3 × 40 run still gets 98 429s, for the reason below.
- **Why some 429s are left at 120 workers.** It's a sim artefact. With 120 coroutines on one Windows event loop at 1200× speed, the lag between taking a token and the vendor counting the start has median 13.6 s, p99 33 s and max 53 s. 11% of starts exceed the 20 s guard. At 40 workers the max was about 19 s. In production this lag is network latency plus clock skew, about 1–2 s. Either way, each 429 is now harmless: no attempt is used up, there is no hot loop, and the retry is jittered.
- **Trade-off.** At defaults, dials drop about 4% (12.5k → 12.0k) and PTPs about 6–9%, which is partly run-to-run noise. The cause is that bursts above about 21 starts/min are now smoothed out instead of being sent and rejected. In return there are no 429 storms and no wasted attempts, and every borrower gets dialed at least once (never-dialed: 0).
- **"Bump to 120" now buys about 11% more dials** (12.0k → 13.5k), because the vendor's start limit is now the bottleneck, not local concurrency. It would also need 120 trunk channels when only 40 are licensed, and the mock doesn't model that. So the extra concurrency still isn't real capacity.
- **Still open:** C6 (about 1000 dials after 19:00), C7 (PII in the log), and C8 (rows left `in_progress` at shutdown, including borrowers claimed while waiting for a token).
