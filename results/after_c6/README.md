# After C1–C6 (calling window checked at dial time)

Reproduce: `python scripts/run_scenarios.py after_c6`. This is an intermediate snapshot, compared against [after_c4c5](../after_c4c5/README.md).

| metric (after C4/C5 → after C6) | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| out_of_window_dials | 1044 → **0** | 1012 → **0** | 1033 → **0** | 998 → **0** | 934 → **0** | 1144 → **0** |
| latest_dial | 20:02 → 18:49 | 20:01 → 18:50 | 20:02 → 18:50 | 20:02 → 18:50 | 20:02 → 18:50 | 20:01 → 18:49 |
| stuck_in_progress | 40 → **0** | 40 → **0** | 40 → **0** | 40 → **0** | 39 → **0** | 120 → **0** |
| attempts_burned_without_dial | 0 → 0 | 1 → 0 | 6 → 0 | 3 → 0 | 3 → 0 | 68 → **0** |
| refunded "window closed before dial" | 1 | 0 | 1 | 1 | 1 | 66 |
| dials_placed | 12026 → 11020 | 12181 → 10894 | 12135 → 10766 | 11864 → 10712 | 11172 → 10081 | 13544 → 11951 |
| ptp_borrowers | 1360 → 1227 | 1435 → 1265 | 1360 → 1238 | 1370 → 1221 | 1303 → 1153 | 1539 → 1360 |
| vendor_429s | 7 → 0 | 0 → 6 | 0 → 10 | 0 → 0 | 0 → 0 | 53 → 28 |
| dup / after-PTP / over-cap / never dialed | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |

3 dispatcher pods × 14 slots (local harness, same as for C4/C5): 0 out of window, latest dial 18:50:07, 0 stuck, 0 429s, worst 60 s window 28 starts.

## What this shows

- **C6 is fixed: no call starts after the 18:50 cutoff.** The remaining fixes were:
  - The hour check (`hour <= 19`) let calls start at 19:59. The window is now `[08:00, 19:00)` IST, and the end is exclusive.
  - The window was checked only when a borrower was queued. A backlog of about 680 queued before 19:00 kept being dialed after it.
  - The timezone wasn't normalised.
- **The window is checked again after the wait for a start token.** A worker that claimed a borrower before 18:50 but got a token only after it now refunds the attempt and sets the retry to 08:00 IST the next day. That happened 66 times at concurrency 120 and about once per run at defaults.
- **Latest CDRs are at 18:50:0x.** The dispatcher checks the cutoff and then calls the vendor API. The vendor timestamps the start after that round trip, which the sim stretches to a few seconds. This is still well inside the legal 19:00 limit, and that gap is exactly what the 10-minute buffer is for.
- **Side effect: nothing is left `in_progress` at the end of the day.** The last calls finish well before the 20:00 shutdown. The leftovers after C1–C5 were all calls started after 19:00.
- **Cost:** about 9–12% fewer dials, because the pacer no longer dials from 18:50 to 20:00. Those calls were illegal.
- **Still open:** C7 (21–24k log lines with phone numbers) and C8 (slot pool over-release, no drain on shutdown, no recovery for rows stranded by a dead pod).
