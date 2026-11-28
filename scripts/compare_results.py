"""Print a before -> after markdown table from two results/<label>/ folders.

    python scripts/compare_results.py before after

Reads results/<label>/<scenario>.json (written by run_scenarios.py) and counts unhandled
errors in logs/<label>_<scenario>.log when the raw log is present locally.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run_scenarios import SCENARIOS  # noqa: E402

METRICS = [
    "dials_placed", "reached_rpc", "ptp_borrowers", "never_dialed", "vendor_429s",
    "stuck_in_progress", "unhandled_errors", "dup_dials_within_10min", "dials_after_ptp",
    "borrowers_over_attempt_cap", "out_of_window_dials", "latest_dial",
    "attempts_burned_without_dial", "log_lines_with_phone_numbers",
]
LOWER_IS_BETTER = set(METRICS) - {"dials_placed", "reached_rpc", "ptp_borrowers", "latest_dial"}


def load(label, scenario):
    path = os.path.join(ROOT, "results", label, f"{scenario}.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        r = json.load(f)
    log = os.path.join(ROOT, "logs", f"{label}_{scenario}.log")
    if os.path.exists(log):
        with open(log, errors="replace") as f:
            r["unhandled_errors"] = sum("unhandled error" in line for line in f)
    r["latest_dial"] = str(r.get("latest_dial") or "-")[11:16]
    return r


def cell(metric, b, a):
    bv = "-" if b is None else b.get(metric, "-")
    av = "-" if a is None else a.get(metric, "-")
    if metric in LOWER_IS_BETTER and av == 0 and bv not in (0, "-"):
        av = "**0**"
    return f"{bv} → {av}"


def main(before, after):
    names = [n for n in SCENARIOS if load(after, n)]
    print("| metric (before → after) | " + " | ".join(names) + " |")
    print("|---|" + "---:|" * len(names))
    rows = {n: (load(before, n), load(after, n)) for n in names}
    for m in METRICS:
        print(f"| {m} | " + " | ".join(cell(m, *rows[n]) for n in names) + " |")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # Windows consoles default to cp1252
    main(sys.argv[1], sys.argv[2])
