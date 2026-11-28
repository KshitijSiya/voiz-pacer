# After P4 runtime changes (drain, recovery, daily reset, timestamp compare, health)

Regression check only: these changes target shutdown, dead pods and multi-day behaviour,
which a one-day single-process sim doesn't exercise. One run, seed 7, vs `after_p3`:

| metric | after_p3 | after_p4_runtime |
|---|---|---|
| dials_placed | 10919 | 10916 |
| ptp_borrowers | 1255 | 1290 |
| vendor_429s | 0 | 0 |
| stuck_in_progress | 0 | 0 |
| dups / after-PTP / over-cap / out-of-window | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| latest_dial | 18:50:02 | 18:49:46 |

Within run-to-run noise. Status counts move slightly (pending 5888 → 5863): borrowers on
their last attempt today now stay `pending` for 08:00 tomorrow instead of `done`.
