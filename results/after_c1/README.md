# After C1 only (hung-INVITE timeout no longer leaks a slot)

Reproduce: `python scripts/run_scenarios.py after_c1`. This is an intermediate snapshot. It shows what the slot leak was hiding. It is not the final "after" result.

| metric (before → after C1) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| dials_placed | 1591 → 12645 | 1590 → 12805 | 1862 → 12624 | 1603 → 12906 | 601 → 11445 | 5654 → 11328 |
| vendor_429s | 352 → 608 | 497 → 1133 | 230 → 820 | 375 → 805 | 390 → 533 | 19003 → 53177 |
| ptp_borrowers | 161 → 1247 | 179 → 1307 | 201 → 1308 | 165 → 1283 | 63 → 1116 | 615 → 1289 |
| never_dialed | 7315 → 3773 | 7325 → 3570 | 7302 → 3514 | 7400 → 3689 | 7600 → 4319 | 4598 → 0 |
| stuck_in_progress | 40 → 40 | 40 → 38 | 40 → 34 | 40 → 40 | 40 → 40 | 113 → 0 |
| unhandled TimeoutError in log | 40 → 0 | 40 → 0 | 40 → 0 | 40 → 0 | 40 → 0 | 119 → 0 |
| handled timeouts in log | 0 → 260 | 0 → 240 | 0 → 234 | 0 → 246 | 0 → 583 | 0 → 233 |
| dup_dials_within_10min | 164 → 3494 | 96 → 4124 | 128 → 3415 | 195 → 2445 | 51 → 2740 | 569 → 760 |
| dials_after_ptp | 139 → 1509 | 158 → 1483 | 218 → 1495 | 160 → 1452 | 24 → 1449 | 317 → 19 |
| borrowers_over_attempt_cap | 39 → 1726 | 56 → 1420 | 284 → 1359 | 0 → 285 | 0 → 1662 | 369 → 16 |
| out_of_window_dials | 0 → 1018 | 0 → 1102 | 0 → 1106 | 0 → 1058 | 0 → 870 | 27 → 0 |
| latest_dial | 12:43 → 20:01 | 14:17 → 20:02 | 15:20 → 20:03 | 12:19 → 20:02 | 10:59 → 20:00 | 20:00 → 15:26 |
| attempts_burned_without_dial | 191 → 588 | 181 → 764 | 169 → 722 | 182 → 688 | 174 → 350 | 2438 → 7546 |
| log_lines_with_phone_numbers | 3494 → 25598 | 3637 → 26467 | 3914 → 25802 | 3541 → 26331 | 1552 → 22800 | 30191 → 75600 |

Dials per hour (seed 7) are now flat at about 1000–1100 from 08h to 19h, where before they fell to 0 by 13h. That rate is what 40 channels can carry: the average call holds a channel for about 2 minutes, so 40 channels give about 19 calls a minute.

## What this shows

- **C1 is fixed.** There are no unhandled errors, every hung INVITE now ends as a `timeout` attempt with a normal retry, and the pacer dials all day at any hang rate.
- **The remaining `stuck_in_progress` rows are not leaks.** I checked the seed-7 run: every stuck borrower's open attempt started between 19:59 and 20:04. These are calls that were still running when the simulator cancelled the pacer at 20:00. They come from C6 (still dialing after 19:00) and C8 (no drain on shutdown). They are not slots lost during the day.
- **Problems that the dead pacer was hiding now show up:**
  - C6: about 900–1100 dials after 19:00 in every default run, where the baseline had 0.
  - C2/C3: repeat dials within 10 min rise about 20× (to 2.4k–4.1k), dials after a PTP rise about 10×, and 1.3k–1.7k borrowers go over the 3-attempt cap. A live pacer keeps redialing from duplicate and stale queue items.
  - C4/C5: 429s roughly double at 40 channels, and attempts burned without a dial triple. At concurrency 120 there are 53k 429s and 7.5k burned attempts.
  - C7: the log now has about 26k lines with phone numbers.
- Concurrency 120 now works through all 8000 borrowers by 15:26, so it has no out-of-window dials. That only means it ran out of work early. It is not a sign of better behaviour, and the mock still doesn't model the 40-channel trunk limit.
