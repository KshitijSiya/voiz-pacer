# Baseline (original code)

Reproduce: `python scripts/run_scenarios.py before` (sequential, ~4 min). Raw logs are in `logs/before_*.log`. They are gitignored because they contain borrower PII; a redacted excerpt is in [log_excerpt.txt](log_excerpt.txt).

| metric | seed7 | seed7 rerun | seed42 | replicas 3 | hang 0.05 | concurrency 120 |
|---|---:|---:|---:|---:|---:|---:|
| dials_placed | 1591 | 1590 | 1862 | 1603 | 601 | 5654 |
| vendor_429s | 352 | 497 | 230 | 375 | 390 | 19003 |
| reached_rpc | 438 | 438 | 488 | 413 | 202 | 1821 |
| ptp_borrowers | 161 | 179 | 201 | 165 | 63 | 615 |
| never_dialed (of 8000) | 7315 | 7325 | 7302 | 7400 | 7600 | 4598 |
| stuck_in_progress | 40 | 40 | 40 | 40 | 40 | 113 |
| unhandled TimeoutError in log | 40 | 40 | 40 | 40 | 40 | 119 |
| dup_dials_within_10min | 164 | 96 | 128 | 195 | 51 | 569 |
| dials_after_ptp | 139 | 158 | 218 | 160 | 24 | 317 |
| borrowers_over_attempt_cap | 39 | 56 | 284 | 0 | 0 | 369 |
| out_of_window_dials | 0 | 0 | 0 | 0 | 0 | 27 |
| latest_dial | 12:43 | 14:17 | 15:20 | 12:19 | 10:59 | 20:00 |
| attempts_burned_without_dial | 191 | 181 | 169 | 182 | 174 | 2438 |
| log_lines_with_phone_numbers | 3494 | 3637 | 3914 | 3541 | 1552 | 30191 |

Dials per hour (seed 7): 08h 859 · 09h 415 · 10h 167 · 11h 101 · 12h 49 · 13h onwards 0.
Max queue depth stays at 500–690 every hour until 19:00, even after dialing has stopped.

## What each INCIDENT symptom looks like here

| Reported symptom | Evidence in the baseline |
|---|---|
| Dials/hour falls off a cliff; restart buys ~2h | Every run ends with exactly `capacity` unhandled `TimeoutError`s, and the same number of borrowers stuck `in_progress` (40/40, or 119 errors and 113 stuck at 120). The traceback ends at `telephony.py:76 sleep(3600)` (a hung INVITE) → `wait_for` timeout. Dose-response: hang rate 0.05 kills the pacer by 10:59; 0.02 kills it around 12:20–15:20. A restart frees the slots, which is why it "recovers". |
| "Queue is full and nothing is stuck in the DB" | The queue is full (500–690) because workers are blocked forever in `slots.acquire()`. The DB has 40 rows stuck `in_progress`. |
| Called twice within minutes | 96–195 repeat dials less than 10 min apart at defaults. 3 replicas is the highest at defaults (195), but this metric is noisy (seed 7 vs its rerun: 164 vs 96), so the replica effect has to be proven by a test, not by this table. |
| Called again right after PTP | 139–218 dials after a PTP at defaults. |
| 3/3 attempts with 0–1 rings | 169–191 borrowers have more attempts counted than CDRs exist. 2438 at concurrency 120, where 429s dominate. |
| Calls at 19:20 / 19:41 | **Masked at defaults**: the pacer is dead before 19:00. With concurrency 120 it survives, and 27 dials land after 19:00 (hour 19: 26 dials, latest at 20:00). |
| "Bump max_concurrency 40→120" | Dials go 3.6× up, but 429s go 54× up (19003, ~3.4 per placed call), with 569 dups, 317 after-PTP calls, 369 borrowers over cap, 27 out-of-window calls and still 113 leaked slots. It delays the collapse instead of fixing it, and it breaks compliance. |
| PII in logs | 1.5k–30k log lines with full mobile numbers. Every `dialing` line also has name and amount. |

## Notes and assumptions

- **Run-to-run noise is large** for some metrics (seed 7 vs rerun: dups 164/96, 429s 352/497, latest dial 12:43/14:17) because the sim clock is real time. Before/after claims will use several runs and seeds.
- The mock vendor models only the 30-starts/60s limit, not the 40-channel trunk cap. At concurrency 120 the real trunk would also reject calls beyond 40 concurrent channels, so these numbers *understate* the harm of that change.
- `borrowers_over_attempt_cap` depends on how long the pacer lives (retries are ≥30 min later), so it can read 0 simply because the pacer died early (replicas 3, hang 0.05).

## Added in P5

`untuned_seed99_hang01.json` (`--seed 99 --hang-rate 0.1`) was run from the baseline commit `03e9d52` during P5, as the "before" for the untuned scenario: 427 dials, dead by 10:27, 40 rows stuck `in_progress`, 1073 log lines with phone numbers. See [results/after](../after/README.md).
