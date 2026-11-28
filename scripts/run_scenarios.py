"""Run the fixed scenario set through sim.run_campaign and save each report.

    python scripts/run_scenarios.py before
    python scripts/run_scenarios.py after

Writes results/<label>/<scenario>.json. Raw logs go to logs/<label>_<scenario>.log
(gitignored: they contain borrower PII). Runs are sequential because the sim is
real-time and parallel runs would distort each other's timing.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCENARIOS = {
    "default_seed7": [],
    "default_seed7_rerun": [],
    "seed42": ["--seed", "42"],
    "replicas3": ["--replicas", "3"],
    "hang005": ["--hang-rate", "0.05"],
    "concurrency120": ["--concurrency", "120"],
    # Untuned: a seed and hang rate never used while fixing, to check the fixes aren't fitted to the above.
    "untuned_seed99_hang01": ["--seed", "99", "--hang-rate", "0.1"],
}


def main(label: str, only: list) -> None:
    out_dir = os.path.join(ROOT, "results", label)
    os.makedirs(out_dir, exist_ok=True)
    summary = {}
    for name, flags in SCENARIOS.items():
        if only and name not in only:
            continue
        out = os.path.join(out_dir, f"{name}.json")
        log = os.path.join("logs", f"{label}_{name}.log")
        cmd = [sys.executable, "-m", "sim.run_campaign", *flags, "--log", log, "--json", out]
        print(f"[{label}] {name}: {' '.join(flags) or '(defaults)'}", flush=True)
        subprocess.run(cmd, cwd=ROOT, check=True, stdout=subprocess.DEVNULL)
        with open(out) as f:
            summary[name] = json.load(f)
    if not only:
        with open(os.path.join(out_dir, "_summary.json"), "w") as f:
            json.dump(summary, f, indent=2)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
