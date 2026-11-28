# VOIZ Campaign Pacer: INC-2411 fix

The pacer decides **who gets called, when, and how fast** in an outbound collections campaign run by an AI voice agent. It sits
between the borrower book (database) and the telephony vendor (SIP trunk). On 24-Nov-2026 it failed in production for Lender A:
dialing collapsed by mid-morning, borrowers were called twice and after promising to pay, attempts were burned without rings,
calls went out after 19:00, and logs leaked borrower PII.

This repo has the root-cause analysis, the code fixes with regression tests, the fixed Terraform and Dockerfile, and the
before/after evidence.

| Read | What's in it |
|---|---|
| [REPORT.md](REPORT.md) | RCA, options and decisions, before/after table, infra, alarms, cost, way forward (≤ 6 pages) |
| [AI_LOG.md](AI_LOG.md) | AI tools used, key prompts, where the AI was wrong and how I caught it |
| [INCIDENT.md](INCIDENT.md) | The incident as reported (input, unchanged) |
| [results/](results/) | Simulator results: `before/`, one folder per fix (`after_c1/` … `after_p4_runtime/`), final `after/` |

```
 borrowers DB ──► Scheduler (x2 replicas) ──► queue (SQS) ──► Dispatcher workers ──► Telephony vendor
                  every 60 s, batch 200       hints only       claim → start token → dial    max 30 starts / 60 s, 40 channels
```

## Approach

1. **Reproduce** the incident in the simulator over six fixed scenarios (`results/before/`).
2. **Prove** each root cause with a regression test that fails on the original code, committed red before its fix.
3. **Fix in masking order** (C1 slot leak → C2/C3 claim → C4/C5 pacing → C6 window → C7 PII → C8 lifecycle), re-running every
   scenario after each fix to see what the previous bug was hiding.
4. **Fix the infrastructure** that amplified it (autoscaling, SQS visibility, stop timeout, fake health check), then security
   and data residency, then alarms.
5. **Verify** on the same scenarios plus one untuned scenario (`results/after/`).

Everything is designed for **several pods**: the database, not the queue or process memory, decides who may be dialed (one
conditional `UPDATE … RETURNING`) and how many calls may start per vendor window (a shared token table).

## Tech stack

- Python 3.11+ (developed on 3.13.5), `asyncio`, **standard library only** for the service
- `pytest` for tests
- SQLite in-memory as the stand-in for RDS Postgres, `asyncio.Queue` as the stand-in for SQS (as in the original repo)
- Terraform (AWS provider 6.x) for ECS Fargate, SQS, RDS, KMS, IAM, CloudWatch in `ap-south-1`; checked with `terraform validate`
  and `checkov`, not deployed
- Docker: `python:3.13.5-slim-bookworm`, non-root

## Layout

| Path | What it is |
|---|---|
| `pacer/` | The service: `dispatcher`, `store` (claim, start tokens, heartbeats), `scheduler`, `compliance`, `recovery`, `health`, `main` |
| `pacer/telephony.py` | Mock vendor. **Not modified** |
| `sim/run_campaign.py` | Replays one calling day (07:55–20:00 IST) in about 40 s. Not modified |
| `sim/report.py` | Measurement harness (reads vendor CDRs and the DB). **Not modified** |
| `tests/` | 46 tests (6 original + 40 new) |
| `scripts/` | `run_scenarios.py` (fixed scenario set), `compare_results.py` (before/after table) |
| `infra/main.tf` | Fixed production infrastructure (+ `.terraform.lock.hcl`) |
| `Dockerfile`, `.dockerignore`, `.env.example` | Container build; local settings template (`.env` is gitignored) |

## Setup

Windows (PowerShell):

```powershell
py -3.13 -m venv .venv
```

```powershell
.venv\Scripts\Activate.ps1
```

```powershell
pip install -r requirements.txt tzdata
```

Linux / macOS:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**Windows `tzdata` note.** Every compliance check runs on IST through `zoneinfo.ZoneInfo("Asia/Kolkata")`. Windows has no
system IANA time-zone database, so without the `tzdata` package that call raises `ZoneInfoNotFoundError`. Linux and the
container use `/usr/share/zoneinfo`, so `tzdata` is not in `requirements.txt`. The Dockerfile fails the build if the zone
can't be loaded.

Optional static tools: keep `checkov` in its own venv. Installed into `.venv`, it downgrades `packaging` and breaks pytest.

```powershell
py -3.13 -m venv .venv-tools; .venv-tools\Scripts\python -m pip install checkov
```

## Run the tests

```powershell
python -m pytest -q
```

46 tests, a few seconds. The dispatcher tests run the real `MockTelephony` and `Scheduler` at simulator speed, so on a heavily
loaded machine the timing-based pacing tests can be slow. Re-run before suspecting the code.

## Run the simulator

```powershell
python -m sim.run_campaign
```

```powershell
python -m sim.run_campaign --seed 42 --replicas 3 --hang-rate 0.05 --concurrency 120 --json out.json
```

`--help` lists the knobs. Logs go to `logs/pacer.log` (gitignored). The sim runs on a real-time clock, so numbers move about
±10% between runs: compare runs from the same machine and use several seeds.

Full scenario set and the before/after table (sequential, ~4.5 min):

```powershell
python scripts/run_scenarios.py after
```

```powershell
python scripts/compare_results.py before after
```

The `before` results come from the original code (commit `03e9d52`). Re-running them means checking out that commit first.

## Infrastructure checks

```powershell
terraform -chdir=infra init -backend=false; terraform -chdir=infra validate
```

```powershell
.venv-tools\Scripts\python -m checkov.main -d infra --framework terraform; .venv-tools\Scripts\python -m checkov.main -f Dockerfile --framework dockerfile
```

No AWS account is used and nothing is deployed. There are no real credentials anywhere in the repo.

## Results at a glance (seed 7, before → after)

| dials | PTP | never dialed | stuck | duplicates | after PTP | out of window | PII log lines |
|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,591 → 10,571 | 161 → 1,251 | 7,315 → 0 | 40 → 0 | 164 → 0 | 139 → 0 | 0 (masked) → 0 | 3,494 → 0 |

All 7 scenarios are in [results/after/README.md](results/after/README.md).
