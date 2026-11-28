# After P3: all code fixes (C1–C7 + slot pool), compared against the original baseline

Reproduce: `python scripts/run_scenarios.py after_p3`. The baseline is in [results/before](../before/README.md). Test suite: 31/31 passing.

| metric (before → after P3) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| dials_placed | 1591 → 10919 | 1590 → 10940 | 1862 → 10898 | 1603 → 10718 | 601 → 10070 | 5654 → 11946 |
| reached_rpc | 438 → 3969 | 438 → 4000 | 488 → 3977 | 413 → 3849 | 202 → 3627 | 1821 → 4269 |
| ptp_borrowers | 161 → 1255 | 179 → 1248 | 201 → 1296 | 165 → 1196 | 63 → 1178 | 615 → 1381 |
| never_dialed (of 8000) | 7315 → **0** | 7325 → **0** | 7302 → **0** | 7400 → **0** | 7600 → **0** | 4598 → **0** |
| vendor_429s | 352 → **0** | 497 → **0** | 230 → **0** | 375 → **0** | 390 → **0** | 19003 → 10 |
| stuck_in_progress | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 113 → **0** |
| unhandled errors in log | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 119 → **0** |
| dup_dials_within_10min | 164 → **0** | 96 → **0** | 128 → **0** | 195 → **0** | 51 → **0** | 569 → **0** |
| dials_after_ptp | 139 → **0** | 158 → **0** | 218 → **0** | 160 → **0** | 24 → **0** | 317 → **0** |
| borrowers_over_attempt_cap | 39 → **0** | 56 → **0** | 284 → **0** | 0 → 0 | 0 → 0 | 369 → **0** |
| out_of_window_dials | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 0 → 0 | 27 → **0** |
| latest_dial | 12:43 → 18:50 | 14:17 → 18:49 | 15:20 → 18:49 | 12:19 → 18:50 | 10:59 → 18:50 | 20:00 → 18:49 |
| attempts_burned_without_dial | 191 → **0** | 181 → **0** | 169 → **0** | 182 → **0** | 174 → **0** | 2438 → **0** |
| log_lines_with_phone_numbers | 3494 → **0** | 3637 → **0** | 3914 → **0** | 3541 → **0** | 1552 → **0** | 30191 → **0** |

Dials per hour at seed 7 are flat at about 1000–1030 from 08h to 17h, and 831 in hour 18 because nothing starts after 18:50. Before, they fell to 0 by 13h.

3 dispatcher pods × 14 slots on one trunk (local harness): 10992 dials, 0 429s, worst 60 s on the vendor clock 28 starts, 0 harm metrics, 0 PII lines, latest dial 18:49:46.

## Notes

- 0 dials after 19:00 in the baseline was a false result: the pacer was already dead by then. "Before" shows 0 at defaults but 27 at concurrency 120.
- "Bump to 120" now gets about 9% more dials than 40 (11.9k vs 10.9k), because the vendor's start limit is the bottleneck. It would also need 120 trunk channels when only 40 are licensed. Not recommended.
- Hung INVITEs (215–513 a day) are now handled as ordinary timeouts and retried with backoff.
- About 5.9k of 8000 borrowers are still `pending` at the end of the day. They were all dialed at least once, and most have retries due. 40 channels and the 30 starts/min limit allow about 11k calls a day, so reaching everyone 3 times needs more trunk capacity, not more pods. This is a capacity planning point for the report.
