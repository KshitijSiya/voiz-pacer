# After C1 + C2/C3 (atomic dial-time claim)

Reproduce: `python scripts/run_scenarios.py after_c2c3`. This is an intermediate snapshot, compared against [after_c1](../after_c1/README.md).

| metric (after C1 → after C2/C3) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| dials_placed | 12645 → 12518 | 12805 → 12568 | 12624 → 12474 | 12906 → 12428 | 11445 → 11319 | 11328 → **3438** |
| reached_rpc | 3177 → 4438 | 3238 → 4466 | 3276 → 4426 | 3265 → 4409 | 2729 → 3928 | 4035 → 1223 |
| ptp_borrowers | 1247 → 1490 | 1307 → 1525 | 1308 → 1465 | 1283 → 1467 | 1116 → 1293 | 1289 → 406 |
| never_dialed | 3773 → 33 | 3570 → 112 | 3514 → 56 | 3689 → 34 | 4319 → 105 | 0 → **5475** |
| dup_dials_within_10min | 3494 → **0** | 4124 → **0** | 3415 → **0** | 2445 → **0** | 2740 → **0** | 760 → **0** |
| dials_after_ptp | 1509 → **0** | 1483 → **0** | 1495 → **0** | 1452 → **0** | 1449 → **0** | 19 → **0** |
| borrowers_over_attempt_cap | 1726 → **0** | 1420 → **0** | 1359 → **0** | 285 → **0** | 1662 → **0** | 16 → **0** |
| vendor_429s | 608 → 1014 | 1133 → 1698 | 820 → 1108 | 805 → 1684 | 533 → 685 | 53177 → 19947 |
| attempts_burned_without_dial | 588 → 803 | 764 → 1253 | 722 → 827 | 688 → 1419 | 350 → 437 | 7546 → 7525 |
| out_of_window_dials | 1018 → 1044 | 1102 → 1043 | 1106 → 1029 | 1058 → 1017 | 870 → 929 | 0 → 0 |
| latest_dial | 20:01 → 20:02 | 20:02 → 20:01 | 20:03 → 20:01 | 20:02 → 20:01 | 20:00 → 20:00 | 15:26 → **11:14** |
| stuck_in_progress | 40 → 37 | 38 → 40 | 34 → 36 | 40 → 35 | 40 → 34 | 0 → 0 |

## What this shows

- **C2/C3 are fixed.** Every scenario now has 0 repeat dials within 10 min, 0 dials after a PTP and 0 borrowers over the cap. That includes 3 scheduler replicas.
- **The same channel time now reaches different people.** The number of dials hardly changed (about 12.5k), but almost every borrower is now reached: never-dialed falls from about 3.6k to 33–112. Right-party contacts rise about 40% and PTPs about 20%. Before, about 30% of all dials went to borrowers who had just been called.
- **Newly surfaced: 429s now lock borrowers out (C4 becomes severe).** At concurrency 120 the pacer stops at 11:14. I checked with a spy run. All 6239 pending borrowers have `attempts = 3`, and 5521 of them were never dialed at all. There are 19,996 attempt rows marked `rate_limited`. A 429 still uses up an attempt, and the borrower goes straight back on the queue. The cap is now enforced at dial time, so three 429s in a row lock the borrower out for the day without a single call. Before this fix, the race-prone check didn't enforce the cap, which hid the problem. The same thing happens on a smaller scale at defaults: attempts burned without a dial rise from about 700 to 800–1400.
- **Still open:** C5 (429s rose because more workers now find claimable borrowers at once), C6 (about 1000 dials after 19:00), C7 (PII in the log). The rows still `in_progress` are again calls in flight at the 20:00 shutdown.
- The queue still holds duplicate items (max depth is still about 660), because the scheduler keeps enqueueing rows that are already queued. They are now harmless, since each one costs a worker one DB round trip and is then dropped.
