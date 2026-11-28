# After: all fixes (P3 code + P4 runtime), compared against the original baseline

Reproduce: `python scripts/run_scenarios.py after`, then `python scripts/compare_results.py before after`
(sequential, ~4.5 min). Baseline: [results/before](../before/README.md). Code at tag `v1.1`. Tests: 46/46.

The untuned scenario (seed 99, hang rate 0.1) was never used while fixing. It checks that the fixes aren't
fitted to the scenarios above. Its "before" was run in P5 from the baseline commit `03e9d52`.

| metric (before → after) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 | **untuned** seed99 hang 0.1 |
|---|---:|---:|---:|---:|---:|---:|---:|
| dials_placed | 1591 → 10571 | 1590 → 10795 | 1862 → 10709 | 1603 → 10470 | 601 → 9995 | 5654 → 12163 | 427 → 8702 |
| reached_rpc | 438 → 3850 | 438 → 3886 | 488 → 3864 | 413 → 3789 | 202 → 3569 | 1821 → 4287 | 133 → 3135 |
| ptp_borrowers | 161 → 1251 | 179 → 1265 | 201 → 1287 | 165 → 1229 | 63 → 1167 | 615 → 1354 | 53 → 983 |
| never_dialed (of 8000) | 7315 → **0** | 7325 → **0** | 7302 → **0** | 7400 → **0** | 7600 → **0** | 4598 → 1 | 7742 → **0** |
| vendor_429s | 352 → 8 | 497 → 1 | 230 → **0** | 375 → **0** | 390 → **0** | 19003 → 174 | 259 → 1 |
| stuck_in_progress | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 113 → **0** | 40 → **0** |
| unhandled errors in log | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 119 → **0** | 40 → **0** |
| dup_dials_within_10min | 164 → **0** | 96 → **0** | 128 → **0** | 195 → **0** | 51 → **0** | 569 → **0** | 17 → **0** |
| dials_after_ptp | 139 → **0** | 158 → **0** | 218 → **0** | 160 → **0** | 24 → **0** | 317 → **0** | 18 → **0** |
| borrowers_over_attempt_cap | 39 → **0** | 56 → **0** | 284 → **0** | 0 → 0 | 0 → 0 | 369 → **0** | 0 → 0 |
| out_of_window_dials | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 27 → **0** | 0 → 0 |
| latest_dial | 12:43 → 18:50 | 14:17 → 18:50 | 15:20 → 18:49 | 12:19 → 18:49 | 10:59 → 18:49 | 20:00 → 18:49 | 10:27 → 18:49 |
| attempts_burned_without_dial | 191 → **0** | 181 → **0** | 169 → **0** | 182 → **0** | 174 → **0** | 2438 → **0** | 187 → **0** |
| log_lines_with_phone_numbers | 3494 → **0** | 3637 → **0** | 3914 → **0** | 3541 → **0** | 1552 → **0** | 30191 → **0** | 1073 → **0** |

Customer-harm and compliance metrics (duplicates, after-PTP, over cap, out of window, burned attempts,
PII) are 0 in all 7 scenarios, the untuned one included. Every run ends with 0 rows `in_progress` and 0 tracebacks.

**Untuned scenario.** Before: dead by 10:27 (379 dials in hour 8, 35 in hour 9, 13 in hour 10, then 0;
40 rows stuck `in_progress`). After: flat ~800 dials/hour all day, and 844 hung INVITEs handled as
timeouts and retried. Throughput is ~18% below the defaults because each hung INVITE holds a channel for
the full 600 s dial timeout. A shorter setup timeout needs the vendor to report "answered", which it
doesn't (way forward).

Dials per hour at seed 7: 08h–17h flat at 937–1017, 18h 819 (no new dials after 18:50).

## Residual 429s are machine-load noise, not a P4 regression

This run shows 8 and 1 429s at defaults and 174 at concurrency 120, against 0 and 10 in `after_p3`. P4
changed the start-token wait (it now wakes on a drain), so I re-ran v1.0 (P3) and HEAD back-to-back on
the same machine:

| run | v1.0 dials / 429s | HEAD (v1.1) dials / 429s |
|---|---|---|
| concurrency 120, run 1 | 12042 / 187 | 12171 / 131 |
| concurrency 120, run 2 | 12100 / 123 | 12215 / 97 |
| defaults, run 1 | 10768 / 0 | 10772 / 6 |
| defaults, run 2 | 10822 / 0 | 10802 / 0 |

Same throughput, and the same 429 range for both versions. The 429s track event-loop lag at 1200× speed
on Windows (see `after_c4c5`: the token-to-vendor lag reaches 30–50 s at 120 workers, longer than the
20 s guard), and the lag depends on what else the machine is running. Each 429 is harmless now: no
attempt is counted and the borrower retries 60–120 s later.

## Notes

- "Bump to 120" gives ~13% more dials than 40 (12.2k vs 10.6–10.8k), because the vendor's 30 starts/min
  is the real limit. It would also need 120 trunk channels when 40 are licensed. Not recommended.
- ~5.9k borrowers are still `pending` at the end of the day at defaults, all of them dialed at least once.
  At 40 channels and 30 starts/min, capacity is ~11k calls/day: that is a capacity question for the report.
- P4 runtime changes (drain, dead-pod recovery, daily reset, time compare, health) are covered by tests,
  not by this sim: a one-day, one-process run never stops a pod or crosses midnight.
