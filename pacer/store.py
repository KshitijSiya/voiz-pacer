"""Borrower + call-attempt store.

Production uses Postgres (RDS). The simulator uses SQLite in-memory with an
artificial await on every call to model network round-trips to the DB.
Timestamps are stored as fixed-width ISO-8601 strings in IST (see ts()), so string
order is time order. On Postgres these columns are timestamptz and this goes away.
"""
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional

from .clock import IST, SimClock

DB_ROUNDTRIP_S = 0.02  # sim seconds per query (~20 ms)

SCHEMA = """
CREATE TABLE borrowers (
    id              INTEGER PRIMARY KEY,
    lender_id       TEXT NOT NULL,
    name            TEXT NOT NULL,
    phone           TEXT NOT NULL,
    amount_due      INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',   -- pending | in_progress | done
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    last_outcome    TEXT,
    attempts_day    TEXT,                               -- IST date that `attempts` counts for
    claimed_by      TEXT                                -- pod holding the row while in_progress
);
CREATE TABLE call_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    borrower_id INTEGER NOT NULL,
    attempt_no  INTEGER NOT NULL,
    started_at  TEXT NOT NULL,
    ended_at    TEXT,
    outcome     TEXT
);
CREATE TABLE dial_start_tokens (
    id           INTEGER PRIMARY KEY,
    last_used_at TEXT NOT NULL
);
CREATE TABLE pods (
    id        TEXT PRIMARY KEY,
    last_seen TEXT NOT NULL
);
"""


def ts(dt: datetime) -> str:
    """Canonical stored form: IST, always with microseconds. IST has no DST, so the
    strings are fixed width and compare in time order. Naive datetimes are refused."""
    if dt.tzinfo is None:
        raise ValueError(f"naive datetime {dt!r}: timestamps must carry a timezone")
    return dt.astimezone(IST).isoformat(timespec="microseconds")


def ist_day(dt: datetime) -> str:
    return dt.astimezone(IST).date().isoformat()


NEVER = ts(datetime(1970, 1, 1, tzinfo=IST))

# `attempts` counts for attempts_day only; a row last attempted on an earlier day starts again
# at 0 (lazy daily reset: no nightly job to coordinate across pods). NULL day = count it.
_ATTEMPTS_TODAY = "(CASE WHEN COALESCE(attempts_day, :day) = :day THEN attempts ELSE 0 END)"


@dataclass
class Borrower:
    id: int
    lender_id: str
    name: str
    phone: str
    amount_due: int
    status: str
    attempts: int
    next_attempt_at: str
    last_outcome: Optional[str]
    attempts_day: Optional[str] = None
    claimed_by: Optional[str] = None


class Store:
    def __init__(self, clock: SimClock):
        self.clock = clock
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    async def _rt(self):
        await self.clock.sleep(DB_ROUNDTRIP_S)

    # ---- seeding -------------------------------------------------------
    def seed(self, rows: List[dict]) -> None:
        rows = [{**r, "next_attempt_at": ts(datetime.fromisoformat(r["next_attempt_at"]))} for r in rows]
        self.db.executemany(
            "INSERT INTO borrowers (id, lender_id, name, phone, amount_due, next_attempt_at)"
            " VALUES (:id, :lender_id, :name, :phone, :amount_due, :next_attempt_at)",
            rows,
        )
        self.db.commit()

    def ensure_start_tokens(self, n: int) -> None:
        """Idempotent; in production this is a migration."""
        self.db.executemany(
            "INSERT OR IGNORE INTO dial_start_tokens (id, last_used_at) VALUES (?, ?)",
            [(i, NEVER) for i in range(1, n + 1)],
        )
        self.db.commit()

    # ---- reads ---------------------------------------------------------
    async def get(self, borrower_id: int) -> Borrower:
        await self._rt()
        row = self.db.execute("SELECT * FROM borrowers WHERE id = ?", (borrower_id,)).fetchone()
        return Borrower(**dict(row))

    async def fetch_due(self, now: datetime, max_attempts: int, limit: int) -> List[Borrower]:
        await self._rt()
        rows = self.db.execute(
            "SELECT * FROM borrowers WHERE status = 'pending' AND next_attempt_at <= :now"
            f" AND {_ATTEMPTS_TODAY} < :cap ORDER BY next_attempt_at, id LIMIT :limit",
            {"now": ts(now), "day": ist_day(now), "cap": max_attempts, "limit": limit},
        ).fetchall()
        return [Borrower(**dict(r)) for r in rows]

    # ---- writes --------------------------------------------------------
    async def claim(self, borrower_id: int, now: datetime, max_attempts: int,
                    pod_id: str = "local") -> Optional[Borrower]:
        """Atomically take a borrower for dialing and count the attempt, only if still due and eligible.

        Check and write are one conditional UPDATE, so of any number of workers or pods
        racing for the same borrower exactly one wins. None = someone else has it,
        it's closed, its backoff hasn't passed, or it's out of attempts.
        """
        await self._rt()
        rows = self.db.execute(
            f"UPDATE borrowers SET status = 'in_progress', attempts = {_ATTEMPTS_TODAY} + 1,"
            " attempts_day = :day, claimed_by = :pod"
            " WHERE id = :id AND status = 'pending' AND next_attempt_at <= :now"
            f" AND {_ATTEMPTS_TODAY} < :cap RETURNING *",
            {"id": borrower_id, "now": ts(now), "day": ist_day(now), "cap": max_attempts, "pod": pod_id},
        ).fetchall()
        self.db.commit()
        return Borrower(**dict(rows[0])) if rows else None

    async def return_unplaced_attempt(self, borrower_id: int, retry_at: datetime, reason: str) -> None:
        """No call was placed (vendor 429, or the window closed before dialing): give the attempt back."""
        await self._rt()
        self.db.execute(
            "UPDATE borrowers SET status = 'pending', attempts = attempts - 1, next_attempt_at = ?,"
            " last_outcome = ?, claimed_by = NULL WHERE id = ? AND status = 'in_progress'",
            (ts(retry_at), reason, borrower_id),
        )
        self.db.commit()

    async def take_dial_start(self, now: datetime, budget: int, window_s: int) -> Optional[float]:
        """Use one of `budget` start tokens shared by every pod; each token is usable once per window.

        So the fleet as a whole never starts more than `budget` calls in any window, however
        many pods run. None = token taken; otherwise seconds until the oldest token frees up.
        The outer re-check of last_used_at makes a lost race return 0 rows (on Postgres add
        FOR UPDATE SKIP LOCKED to the subquery).
        """
        await self._rt()
        cutoff = ts(now - timedelta(seconds=window_s))
        got = self.db.execute(
            "UPDATE dial_start_tokens SET last_used_at = ? WHERE last_used_at < ? AND id = ("
            " SELECT id FROM dial_start_tokens WHERE id <= ? AND last_used_at < ?"
            " ORDER BY last_used_at LIMIT 1) RETURNING id",
            (ts(now), cutoff, budget, cutoff),
        ).fetchall()
        self.db.commit()
        if got:
            return None
        oldest = self.db.execute(
            "SELECT MIN(last_used_at) FROM dial_start_tokens WHERE id <= ?", (budget,)
        ).fetchone()[0]
        frees_at = datetime.fromisoformat(oldest) + timedelta(seconds=window_s)
        return max((frees_at - now).total_seconds(), 0.0)

    async def insert_attempt(self, borrower_id: int, attempt_no: int, started_at: datetime) -> int:
        await self._rt()
        cur = self.db.execute(
            "INSERT INTO call_attempts (borrower_id, attempt_no, started_at) VALUES (?, ?, ?)",
            (borrower_id, attempt_no, ts(started_at)),
        )
        self.db.commit()
        return cur.lastrowid

    async def finish_attempt(self, attempt_id: int, ended_at: datetime, outcome: str) -> None:
        await self._rt()
        self.db.execute(
            "UPDATE call_attempts SET ended_at = ?, outcome = ? WHERE id = ?",
            (ts(ended_at), outcome, attempt_id),
        )
        self.db.commit()

    async def schedule_retry(self, borrower_id: int, at: datetime, outcome: str) -> None:
        await self._rt()
        self.db.execute(
            "UPDATE borrowers SET status = 'pending', next_attempt_at = ?, last_outcome = ?,"
            " claimed_by = NULL WHERE id = ?",
            (ts(at), outcome, borrower_id),
        )
        self.db.commit()

    async def close(self, borrower_id: int, outcome: str) -> None:
        await self._rt()
        self.db.execute(
            "UPDATE borrowers SET status = 'done', last_outcome = ?, claimed_by = NULL WHERE id = ?",
            (outcome, borrower_id),
        )
        self.db.commit()

    # ---- pod liveness + recovery ---------------------------------------
    async def heartbeat(self, pod_id: str, now: datetime) -> None:
        await self._rt()
        self.db.execute(
            "INSERT INTO pods (id, last_seen) VALUES (?, ?)"
            " ON CONFLICT(id) DO UPDATE SET last_seen = excluded.last_seen",
            (pod_id, ts(now)),
        )
        self.db.commit()

    async def deregister(self, pod_id: str) -> None:
        await self._rt()
        self.db.execute("DELETE FROM pods WHERE id = ?", (pod_id,))
        self.db.commit()

    async def recover_stranded(self, now: datetime, dead_after_s: int, retry_at: datetime) -> List[int]:
        """Hand back borrowers left in_progress by a pod that stopped heartbeating (crash, SIGKILL,
        OOM). We can't know whether its call reached the borrower, so the attempt stays counted
        and the retry waits a full backoff: a live-but-slow pod's call (<= dial timeout) is over
        long before anyone may dial the borrower again. Safe to run on every pod at once."""
        await self._rt()
        p = {"cutoff": ts(now - timedelta(seconds=dead_after_s)), "now": ts(now), "retry": ts(retry_at)}
        ids = [r[0] for r in self.db.execute(
            "UPDATE borrowers SET status = 'pending', next_attempt_at = :retry, last_outcome = 'abandoned',"
            " claimed_by = NULL WHERE status = 'in_progress' AND (claimed_by IS NULL"
            " OR claimed_by NOT IN (SELECT id FROM pods WHERE last_seen >= :cutoff)) RETURNING id", p).fetchall()]
        self.db.executemany(
            "UPDATE call_attempts SET ended_at = ?, outcome = 'abandoned' WHERE borrower_id = ? AND ended_at IS NULL",
            [(p["now"], i) for i in ids])
        self.db.commit()
        return ids

    # ---- reporting (sync, used by sim only) ----------------------------
    def snapshot(self) -> List[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM borrowers").fetchall()]

    def attempts_snapshot(self) -> List[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM call_attempts").fetchall()]
