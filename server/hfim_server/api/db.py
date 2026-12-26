# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""FIM gateway SQLite ledger.

A single-file durable record of every campaign the gateway has dispatched,
its per-injection runs, and an append-only audit log of state-changing API
calls. Three tables, WAL mode.

Design invariants:

  - The ledger is ADDITIVE. It records what the gateway already does; it
    never gates, blocks, or alters a campaign run. If FIM_PERSIST=0 the
    gateway calls Ledger.disabled(), every method is a no-op, and the
    server runs campaigns without recording them. That is the off switch.
  - Every row is scoped by Unix user (the SO_PEERCRED-resolved name, no
    'fim-' prefix). list/status/cancel filter by that user so one student
    can never see or touch another's campaigns.
  - One writer, many readers. WAL + synchronous=NORMAL gives dozens of
    concurrent readers and a single writer, which is exactly the
    one-API-process topology.

The connection is opened with check_same_thread=False because the gateway
drains child stdout on daemon threads (see server.py). All writes go
through a single threading.Lock so the "one writer" invariant holds even
when a drain thread and the request handler both touch the db.
"""
import json
import os
import sqlite3
import threading
import time
from typing import Optional

# 3 tables, WAL mode. Kept as one string so a fresh checkout
# six months from now builds an identical schema with no migration step.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    id              TEXT PRIMARY KEY,
    user            TEXT NOT NULL,
    config_yaml     TEXT NOT NULL,
    priority        TEXT NOT NULL DEFAULT 'normal',
    status          TEXT NOT NULL DEFAULT 'queued',
    submitted       INTEGER NOT NULL,
    completed       INTEGER NOT NULL DEFAULT 0,
    outcomes_json   TEXT NOT NULL DEFAULT '{}',
    created_at      INTEGER NOT NULL,
    finished_at     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_campaigns_user_status ON campaigns(user, status);

CREATE TABLE IF NOT EXISTS runs (
    job_id          TEXT PRIMARY KEY,
    campaign_id     TEXT NOT NULL REFERENCES campaigns(id),
    register        TEXT,
    bit_position    INTEGER,
    icount          INTEGER,
    outcome         TEXT NOT NULL,
    duration_ms     INTEGER,
    uart_hash       TEXT,
    artifact_path   TEXT,
    finished_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_campaign ON runs(campaign_id);

CREATE TABLE IF NOT EXISTS audit_log (
    ts          INTEGER NOT NULL,
    user        TEXT NOT NULL,
    action      TEXT NOT NULL,
    campaign_id TEXT,
    details     TEXT
);
"""

# Campaign status values. The gateway only ever uses a subset
# (queued -> running -> done|failed|cancelled); the queue path can add
# 'cancelling'.
_VALID_STATUS = {
    "queued", "running", "cancelling", "cancelled", "done", "failed",
}


def _now() -> int:
    return int(time.time())


class Ledger:
    """SQLite-backed campaign ledger. Construct via open() or disabled()."""

    def __init__(self, conn: Optional[sqlite3.Connection]):
        self._conn = conn
        self._lock = threading.Lock()

    # ----- construction --------------------------------------------------

    @classmethod
    def open(cls, db_path: str) -> "Ledger":
        """Open (creating if needed) the ledger at db_path and ensure schema.

        ":memory:" is accepted for tests. A real path's parent dir is
        created if absent so a fresh deploy doesn't fail on a missing
        /var/fim/db.
        """
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # PRAGMAs. WAL is a no-op (and harmless) for :memory:.
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        # WAL gives one-writer/many-readers, but the gateway and the worker
        # are two SEPARATE writer processes when FIM_PERSIST=1 (submit row
        # from the gateway, per-injection runs + finish from the worker).
        # Without a busy timeout a concurrent write raises "database is
        # locked" immediately; wait up to 5s for the other writer instead.
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript(_SCHEMA)
        conn.commit()
        return cls(conn)

    @classmethod
    def disabled(cls) -> "Ledger":
        """A ledger that records nothing. Reads return empty. The FIM_PERSIST=0
        off switch: the server keeps no campaign state."""
        return cls(None)

    @classmethod
    def from_env(cls) -> "Ledger":
        """Build the ledger the server should use, honoring FIM_PERSIST.

        FIM_PERSIST unset or '0' -> disabled().
        FIM_PERSIST=1            -> open(FIM_DB_PATH or default).
        """
        if os.environ.get("FIM_PERSIST", "0") != "1":
            return cls.disabled()
        db_path = os.environ.get("FIM_DB_PATH", "/var/fim/fim.db")
        return cls.open(db_path)

    @property
    def enabled(self) -> bool:
        return self._conn is not None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    # ----- writes --------------------------------------------------------

    def record_submit(
        self,
        campaign_id: str,
        user: str,
        config_yaml: str,
        submitted: int,
        priority: str = "normal",
    ) -> None:
        """Insert a campaign at status='running' and audit the submit.

        submitted is the planned injection count. We don't know the real
        count until the runner reports it, so callers pass their best
        estimate (the submitter knows -n); 0 is acceptable and updated later.
        """
        if self._conn is None:
            return
        with self._lock:
            # Upsert, not a plain INSERT. A worker
            # may have already auto-created a placeholder campaign row
            # (submitted=0, empty user/config) via
            # record_run_and_check_complete when it recorded a run
            # before this registration became visible. A plain INSERT
            # would then PRIMARY-KEY-conflict and lose the real
            # submit/user/config. ON CONFLICT fills in the authoritative
            # values over the placeholder while preserving the already
            # counted `completed` (untouched here).
            self._conn.execute(
                "INSERT INTO campaigns "
                "(id, user, config_yaml, priority, status, submitted, "
                " created_at) VALUES (?, ?, ?, ?, 'running', ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET "
                "  user=excluded.user, config_yaml=excluded.config_yaml, "
                "  priority=excluded.priority, status='running', "
                "  submitted=excluded.submitted",
                (campaign_id, user, config_yaml, priority, submitted, _now()),
            )
            self._audit(user, "submit", campaign_id, None)
            self._conn.commit()

    def record_finish(
        self,
        campaign_id: str,
        rc: int,
        outcomes: Optional[dict] = None,
        completed: Optional[int] = None,
    ) -> None:
        """Move a campaign to a terminal status (done if rc==0 else failed)."""
        if self._conn is None:
            return
        status = "done" if rc == 0 else "failed"
        with self._lock:
            sets = ["status = ?", "finished_at = ?"]
            params: list = [status, _now()]
            if outcomes is not None:
                sets.append("outcomes_json = ?")
                params.append(json.dumps(outcomes))
            if completed is not None:
                sets.append("completed = ?")
                params.append(completed)
            params.append(campaign_id)
            self._conn.execute(
                f"UPDATE campaigns SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            self._conn.commit()

    def record_run(
        self,
        job_id: str,
        campaign_id: str,
        outcome: str,
        register: Optional[str] = None,
        bit_position: Optional[int] = None,
        icount: Optional[int] = None,
        duration_ms: Optional[int] = None,
        uart_hash: Optional[str] = None,
        artifact_path: Optional[str] = None,
    ) -> None:
        """Insert one per-injection run row (the parallel path fills these per worker)."""
        if self._conn is None:
            return
        with self._lock:
            # Same FK self-heal as
            # record_run_and_check_complete. Guarantee the parent
            # campaign row exists so this worker's run is never lost to
            # a not-yet-visible registration (WAL cross-connection lag).
            # No-op when the row is already present; record_submit
            # upserts the authoritative values over any placeholder.
            self._conn.execute(
                "INSERT OR IGNORE INTO campaigns "
                "(id, user, config_yaml, priority, status, submitted, "
                " created_at) VALUES (?, '', '', 'normal', 'running', "
                " 0, ?)",
                (campaign_id, _now()),
            )
            self._conn.execute(
                "INSERT INTO runs (job_id, campaign_id, register, "
                "bit_position, icount, outcome, duration_ms, uart_hash, "
                "artifact_path, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, campaign_id, register, bit_position, icount,
                 outcome, duration_ms, uart_hash, artifact_path, _now()),
            )
            self._conn.execute(
                "UPDATE campaigns SET completed = completed + 1 WHERE id = ?",
                (campaign_id,),
            )
            self._conn.commit()

    def record_run_and_check_complete(
        self,
        job_id: str,
        campaign_id: str,
        outcome: str,
        register: Optional[str] = None,
        bit_position: Optional[int] = None,
        icount: Optional[int] = None,
        duration_ms: Optional[int] = None,
    ) -> bool:
        """Insert one run row, bump completed, and report if this was the LAST.

        Parallel path: N workers each record one injection. Exactly
        one of them must see completed == submitted and run consolidation.
        Doing the insert, the increment, and the compare under ONE lock makes
        that determination atomic -- no two workers both think they finished
        the campaign, and none misses it. Returns True iff, after this row,
        completed >= submitted and submitted > 0. Disabled ledger -> False.
        """
        if self._conn is None:
            return False
        # The N workers are SEPARATE PROCESSES, so self._lock (a thread lock)
        # gives no mutual exclusion between them. The increment+read must be
        # serialized at the DATABASE: BEGIN IMMEDIATE takes SQLite's write lock
        # up front (busy_timeout=5000 makes contenders wait, not race), so the
        # read-modify-write of completed cannot interleave -- without this two
        # workers both read completed=N and both write N+1, losing an increment
        # and firing consolidation short.
        # UPDATE ... RETURNING reads the post-increment value in the same
        # statement, so the "am I last?" decision is taken on a consistent count.
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                # Guarantee the parent campaign row
                # exists before the FK-constrained run insert. A worker
                # can reach this before the gateway's campaign row is
                # visible to THIS connection (WAL cross-connection
                # snapshot lag, or a lost/rare-race registration), and
                # runs.campaign_id -> campaigns(id) would then FK-fail,
                # ROLLING BACK and LOSING the injection result entirely.
                # BEGIN IMMEDIATE already took the write lock so we now
                # see the latest committed state; INSERT OR IGNORE is a
                # no-op in the normal case (row present) and self-heals
                # the race otherwise. An auto-created placeholder carries
                # submitted=0, so the "am I last?" check below stays
                # False until the real record_submit updates submitted -
                # consolidation cannot fire prematurely.
                self._conn.execute(
                    "INSERT OR IGNORE INTO campaigns "
                    "(id, user, config_yaml, priority, status, submitted, "
                    " created_at) VALUES (?, '', '', 'normal', 'running', "
                    " 0, ?)",
                    (campaign_id, _now()),
                )
                self._conn.execute(
                    "INSERT INTO runs (job_id, campaign_id, register, "
                    "bit_position, icount, outcome, duration_ms, finished_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (job_id, campaign_id, register, bit_position, icount,
                     outcome, duration_ms, _now()),
                )
                row = self._conn.execute(
                    "UPDATE campaigns SET completed = completed + 1 "
                    "WHERE id = ? RETURNING completed, submitted",
                    (campaign_id,),
                ).fetchone()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if row is None:
            return False
        submitted = row["submitted"]
        return submitted > 0 and row["completed"] >= submitted

    def has_run(self, job_id: str) -> bool:
        """True if a run row for job_id is already durable. runs.job_id is the
        primary key, so this is the dedup a redelivered job checks before it
        runs (and would be counted) a second time."""
        if self._conn is None:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM runs WHERE job_id = ?", (job_id,)
            ).fetchone()
        return row is not None

    def owner(self, campaign_id: str) -> Optional[str]:
        """The user of a campaign, for the Server administration."""
        if self._conn is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT user FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        return row["user"] if row is not None else None

    def run_outcome(self, job_id: str) -> Optional[str]:
        """The outcome recorded for job_id."""
        if self._conn is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT outcome FROM runs WHERE job_id = ?", (job_id,)).fetchone()
        return row["outcome"] if row is not None else None

    def closing_job(self, campaign_id: str) -> Optional[str]:
        """The job whose run closed the campaign's count, or None while runs
        are missing. Runs are inserted under the write lock, so the one that
        closed the count is the last row."""
        if self._conn is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT r.job_id, (SELECT COUNT(*) FROM runs WHERE campaign_id = c.id) AS n, "
                "c.submitted FROM runs r JOIN campaigns c ON c.id = r.campaign_id "
                "WHERE c.id = ? ORDER BY r.rowid DESC LIMIT 1", (campaign_id,)).fetchone()
        if row is None or not row["submitted"] or row["n"] < row["submitted"]:
            return None
        return row["job_id"]

    def campaign_progress(self, campaign_id: str) -> dict:
        """{status, submitted, completed} for a campaign, not user-scoped.
        Worker-internal (fan-in bookkeeping); never exposed over the API.
        Empty dict when disabled or unknown."""
        if self._conn is None:
            return {}
        with self._lock:
            row = self._conn.execute(
                "SELECT status, submitted, completed FROM campaigns "
                "WHERE id = ?", (campaign_id,)
            ).fetchone()
        return dict(row) if row is not None else {}

    def record_note(self, campaign_id: str, action: str,
                    details: Optional[str]) -> None:
        """Append an audit row about a campaign (e.g. 'partial' with the
        missing indices) attributed to the campaign's owner."""
        if self._conn is None:
            return
        with self._lock:
            row = self._conn.execute(
                "SELECT user FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            user = row["user"] if row is not None else ""
            self._audit(user, action, campaign_id, details)
            self._conn.commit()

    def mark_failed(self, campaign_id: str, reason: str) -> None:
        """Stamp a campaign failed outside the runner (e.g. the gateway could
        not enqueue all of its jobs), with the reason in the audit log, so it
        never sits in 'running' waiting for jobs that do not exist."""
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE campaigns SET status = 'failed', finished_at = ? "
                "WHERE id = ?", (_now(), campaign_id),
            )
            row = self._conn.execute(
                "SELECT user FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            self._audit(row["user"] if row is not None else "", "failed",
                        campaign_id, reason)
            self._conn.commit()

    def mark_cancelling(self, campaign_id: str, user: str) -> bool:
        """Audit + set status='cancelling' if the campaign belongs to user.

        Returns False (and writes nothing) if the campaign is not the
        caller's. This is the row-level scoping that stops one student
        cancelling another's campaign.
        """
        if self._conn is None:
            # Disabled ledger cannot prove ownership, so it cannot authorize.
            # server.py only consults this when persistence is on.
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT user FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if row is None or row["user"] != user:
                return False
            # A campaign that ended keeps its status: no Job of it is left to
            # move it on from 'cancelling'.
            self._conn.execute(
                "UPDATE campaigns SET status = 'cancelling' WHERE id = ? "
                "AND status IN ('queued', 'running')",
                (campaign_id,),
            )
            self._audit(user, "cancel", campaign_id, None)
            self._conn.commit()
            return True

    def _audit(
        self, user: str, action: str, campaign_id: Optional[str],
        details: Optional[str],
    ) -> None:
        """Append-only audit row. Caller holds self._lock and commits."""
        self._conn.execute(
            "INSERT INTO audit_log (ts, user, action, campaign_id, details) "
            "VALUES (?, ?, ?, ?, ?)",
            (_now(), user, action, campaign_id, details),
        )

    def mark_cancelled(self, campaign_id: str) -> None:
        """A cancelling campaign whose Jobs a worker skipped is over."""
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute(
                "UPDATE campaigns SET status = 'cancelled', finished_at = ? "
                "WHERE id = ? AND status = 'cancelling'",
                (_now(), campaign_id),
            )
            self._conn.commit()

    def active_campaigns(self) -> list[str]:
        """Ids of the campaigns that are not terminal, for /healthz. Not
        user-scoped: the ledger is one account's, and /healthz is read by
        the Server administration before a Release Switch."""
        if self._conn is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM campaigns WHERE status IN "
                "('queued', 'running', 'cancelling') ORDER BY created_at"
            ).fetchall()
        return [r["id"] for r in rows]

    # ----- reads (always user-scoped) -----------------------------------

    def list_campaigns(self, user: str, limit: int = 50) -> list[dict]:
        """Campaigns owned by user, newest first. Empty when disabled."""
        if self._conn is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM campaigns WHERE user = ? "
                "ORDER BY created_at DESC LIMIT ?",
                (user, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_campaign(self, campaign_id: str, user: str) -> Optional[dict]:
        """One campaign, only if it belongs to user. None otherwise.

        The user filter is in the WHERE clause on purpose: a wrong owner
        is indistinguishable from a missing id, so a student cannot probe
        for the existence of another's campaigns.
        """
        if self._conn is None:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM campaigns WHERE id = ? AND user = ?",
                (campaign_id, user),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_runs(self, campaign_id: str, user: str) -> list[dict]:
        """Run rows for a campaign, only if the campaign belongs to user."""
        if self._conn is None:
            return []
        with self._lock:
            owner = self._conn.execute(
                "SELECT user FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
            if owner is None or owner["user"] != user:
                return []
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE campaign_id = ? "
                "ORDER BY finished_at ASC",
                (campaign_id,),
            ).fetchall()
        return [dict(r) for r in rows]
