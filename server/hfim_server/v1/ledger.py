# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Submissions, their campaigns, events and Jobs, in the account Ledger.

The tables live in the same SQLite file as the campaign ledger of
hfim_server.api.db (FIM_DB_PATH), which the Gateway and the workers of one
account share. Events carry the table's increasing row id, so a client that
reconnects with Last-Event-ID n gets every event after n and nothing twice.

The Concurrency Cap is enforced here: `release()`
takes the next injection indices of a Submission only while fewer than the
cap of their campaign are in flight, inside one write transaction, so two
workers that finish at the same moment cannot both release past the cap.
"""
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

TERMINAL = ("succeeded", "failed", "cancelled")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS v1_submissions (
    id            TEXT PRIMARY KEY,
    member        TEXT NOT NULL,
    workspace     TEXT NOT NULL,
    body_hash     TEXT NOT NULL,
    body_json     TEXT NOT NULL,
    answer_json   TEXT NOT NULL,
    state         TEXT NOT NULL,
    transport     TEXT NOT NULL,
    reason        TEXT,
    created_at    REAL NOT NULL,
    ended_at      REAL
);
CREATE INDEX IF NOT EXISTS idx_v1_sub_member ON v1_submissions(member, created_at);

CREATE TABLE IF NOT EXISTS v1_campaigns (
    campaign_id     TEXT PRIMARY KEY,
    submission_id   TEXT NOT NULL,
    position        INTEGER NOT NULL,
    config_path     TEXT NOT NULL,
    output_dir      TEXT NOT NULL,
    state           TEXT NOT NULL,
    exit_code       INTEGER,
    reason          TEXT,
    job_shape       TEXT,
    keys_json       TEXT NOT NULL DEFAULT '{}',
    injections      INTEGER NOT NULL DEFAULT 0,
    harts           INTEGER NOT NULL DEFAULT 1,
    cap             INTEGER NOT NULL DEFAULT 1,
    next_index      INTEGER NOT NULL DEFAULT 0,
    inflight        INTEGER NOT NULL DEFAULT 0,
    completed       INTEGER NOT NULL DEFAULT 0,
    outcomes_json   TEXT NOT NULL DEFAULT '{}',
    manifest_served INTEGER NOT NULL DEFAULT 0,
    deleted         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_v1_camp_sub ON v1_campaigns(submission_id, position);

CREATE TABLE IF NOT EXISTS v1_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id TEXT NOT NULL,
    ts            REAL NOT NULL,
    event         TEXT NOT NULL,
    data_json     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_v1_events_sub ON v1_events(submission_id, id);

CREATE TABLE IF NOT EXISTS v1_jobs (
    job_id        TEXT PRIMARY KEY,
    submission_id TEXT NOT NULL,
    campaign_id   TEXT NOT NULL,
    kind          TEXT NOT NULL,
    idx           INTEGER,
    started_at    REAL,
    ended_at      REAL,
    outcome       TEXT
);
CREATE INDEX IF NOT EXISTS idx_v1_jobs_sub ON v1_jobs(submission_id);

CREATE TABLE IF NOT EXISTS v1_notify (
    member        TEXT PRIMARY KEY,
    target_json   TEXT NOT NULL
);
"""


_OPEN: Dict[str, "V1Ledger"] = {}


def _now() -> float:
    return time.time()


class V1Ledger:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=10000;")
        self._conn.executescript(_SCHEMA)

    @classmethod
    def from_env(cls) -> "V1Ledger":
        """One connection per process and Ledger file: a worker asks for it
        for every Job it runs."""
        path = os.environ.get("FIM_DB_PATH", "/var/fim/fim.db")
        if path not in _OPEN:
            _OPEN[path] = cls(path)
        return _OPEN[path]

    # -- plumbing ---------------------------------------------------------------

    def _q(self, sql: str, args: tuple = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid

    def _tx(self):
        ledger = self

        class _Tx:
            def __enter__(self):
                ledger._lock.acquire()
                ledger._conn.execute("BEGIN IMMEDIATE")
                return ledger._conn

            def __exit__(self, exc_type, *rest):
                try:
                    ledger._conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    ledger._lock.release()
                return False
        return _Tx()

    # -- events -------------------------------------------------------------------

    def event(self, sid: str, name: str, data: Dict[str, Any]) -> int:
        return self._x("INSERT INTO v1_events (submission_id, ts, event, data_json) "
                       "VALUES (?, ?, ?, ?)", (sid, _now(), name, json.dumps(data)))

    def events_after(self, sid: str, after: int, limit: int = 500) -> List[Dict[str, Any]]:
        rows = self._q("SELECT id, event, data_json FROM v1_events WHERE submission_id = ? "
                       "AND id > ? ORDER BY id LIMIT ?", (sid, after, limit))
        return [{"id": r["id"], "event": r["event"], "data": json.loads(r["data_json"])}
                for r in rows]

    def end_event(self, sid: str) -> Optional[Dict[str, Any]]:
        """The `end` event of a Submission, or None while it runs."""
        rows = self._q("SELECT id, event, data_json FROM v1_events WHERE submission_id = ? "
                       "AND event = 'end' ORDER BY id DESC LIMIT 1", (sid,))
        return ({"id": rows[0]["id"], "event": rows[0]["event"],
                 "data": json.loads(rows[0]["data_json"])} if rows else None)

    # -- Submissions ------------------------------------------------------------------

    def submission(self, sid: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT * FROM v1_submissions WHERE id = ?", (sid,))
        return dict(rows[0]) if rows else None

    def campaigns(self, sid: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM v1_campaigns WHERE submission_id = ? "
                                         "ORDER BY position", (sid,))]

    def campaign(self, cid: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT * FROM v1_campaigns WHERE campaign_id = ?", (cid,))
        return dict(rows[0]) if rows else None

    def list_submissions(self, member: str, limit: int) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM v1_submissions WHERE member = ? "
                                         "ORDER BY created_at DESC LIMIT ?", (member, limit))]

    def existing_campaign_ids(self, cids: List[str]) -> List[str]:
        if not cids:
            return []
        marks = ",".join("?" * len(cids))
        return [r["campaign_id"] for r in
                self._q(f"SELECT campaign_id FROM v1_campaigns WHERE campaign_id IN ({marks})",
                        tuple(cids))]

    def create(self, sid: str, member: str, workspace: str, body_hash: str, body: Dict,
               answer: Dict, transport: str, campaigns: List[Dict[str, Any]]) -> None:
        with self._tx() as c:
            c.execute("INSERT INTO v1_submissions (id, member, workspace, body_hash, body_json, "
                      "answer_json, state, transport, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      (sid, member, workspace, body_hash, json.dumps(body), json.dumps(answer),
                       "staged", transport, _now()))
            for i, camp in enumerate(campaigns):
                c.execute("INSERT INTO v1_campaigns (campaign_id, submission_id, position, "
                          "config_path, output_dir, state, job_shape) VALUES (?,?,?,?,?,?,?)",
                          (camp["campaign_id"], sid, i, camp["config_path"],
                           camp["output_dir"], "staged", camp["job_shape"]))

    def set_submission(self, sid: str, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE v1_submissions SET {sets} WHERE id = ?", (*fields.values(), sid))

    def set_campaign(self, cid: str, **fields) -> None:
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE v1_campaigns SET {sets} WHERE campaign_id = ?",
                (*fields.values(), cid))

    def is_cancelled(self, sid: str) -> bool:
        rows = self._q("SELECT state FROM v1_submissions WHERE id = ?", (sid,))
        return bool(rows) and rows[0]["state"] == "cancelled"

    def cancel(self, sid: str) -> Tuple[str, bool]:
        """(state, changed). A terminal Submission keeps its state."""
        with self._tx() as c:
            row = c.execute("SELECT state FROM v1_submissions WHERE id = ?", (sid,)).fetchone()
            if row is None:
                return "", False
            if row["state"] in TERMINAL:
                return row["state"], False
            c.execute("UPDATE v1_submissions SET state = 'cancelled', ended_at = ?, "
                      "reason = 'cancelled by the Member' WHERE id = ?", (_now(), sid))
            c.execute("UPDATE v1_campaigns SET state = 'cancelled' WHERE submission_id = ? "
                      "AND state NOT IN ('succeeded', 'failed', 'cancelled')", (sid,))
        return "cancelled", True

    # -- Jobs and the Concurrency Cap ------------------------------------------------------

    def release(self, sid: str) -> List[Tuple[str, int]]:
        """The (campaign id, index) pairs to enqueue now: in campaign order,
        while the Submission has fewer Injection Jobs in flight than the
        cap of the campaign whose job would start."""
        out: List[Tuple[str, int]] = []
        with self._tx() as c:
            sub = c.execute("SELECT state FROM v1_submissions WHERE id = ?", (sid,)).fetchone()
            if sub is None or sub["state"] in TERMINAL:
                return out
            rows = c.execute("SELECT * FROM v1_campaigns WHERE submission_id = ? "
                             "ORDER BY position", (sid,)).fetchall()
            inflight = sum(r["inflight"] for r in rows)
            for r in rows:
                if r["state"] != "running" or r["job_shape"] != "injections":
                    continue
                nxt, n = r["next_index"], r["inflight"]
                while nxt < r["injections"] and inflight < max(1, r["cap"]):
                    out.append((r["campaign_id"], nxt))
                    nxt += 1
                    n += 1
                    inflight += 1
                c.execute("UPDATE v1_campaigns SET next_index = ?, inflight = ? "
                          "WHERE campaign_id = ?", (nxt, n, r["campaign_id"]))
        return out

    def job_start(self, job_id: str, sid: str, cid: str, kind: str,
                  idx: Optional[int]) -> bool:
        """Mark a Job started, unless its Submission was cancelled: the
        check and the mark are one transaction with the cancel."""
        with self._tx() as c:
            row = c.execute("SELECT state FROM v1_submissions WHERE id = ?", (sid,)).fetchone()
            if row is None or row["state"] in TERMINAL:
                return False
            c.execute("INSERT OR REPLACE INTO v1_jobs (job_id, submission_id, campaign_id, "
                      "kind, idx, started_at) VALUES (?,?,?,?,?,?)",
                      (job_id, sid, cid, kind, idx, _now()))
        return True

    def job_end(self, job_id: str, outcome: str) -> None:
        self._x("UPDATE v1_jobs SET ended_at = ?, outcome = ? WHERE job_id = ?",
                (_now(), outcome, job_id))

    def job(self, job_id: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT * FROM v1_jobs WHERE job_id = ?", (job_id,))
        return dict(rows[0]) if rows else None

    def injection_done(self, cid: str, outcome: str,
                       job_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Count one injection of a campaign. With job_id, the Job's end and
        the count are one transaction, and a Job that ended already is not
        counted again (None)."""
        with self._tx() as c:
            if job_id is not None:
                ended = c.execute("SELECT ended_at FROM v1_jobs WHERE job_id = ?",
                                  (job_id,)).fetchone()
                if ended is not None and ended["ended_at"] is not None:
                    return None
                c.execute("UPDATE v1_jobs SET ended_at = ?, outcome = ? WHERE job_id = ?",
                          (_now(), outcome, job_id))
            row = c.execute("SELECT outcomes_json, completed, inflight FROM v1_campaigns "
                            "WHERE campaign_id = ?", (cid,)).fetchone()
            outcomes = json.loads(row["outcomes_json"] or "{}")
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            c.execute("UPDATE v1_campaigns SET outcomes_json = ?, completed = ?, "
                      "inflight = ? WHERE campaign_id = ?",
                      (json.dumps(outcomes), row["completed"] + 1,
                       max(0, row["inflight"] - 1), cid))
        return self.campaign(cid)

    def jobs(self, sid: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._q("SELECT * FROM v1_jobs WHERE submission_id = ? "
                                         "ORDER BY started_at", (sid,))]

    def finish_campaign(self, cid: str, state: str, exit_code: int,
                        reason: Optional[str] = None) -> bool:
        """Terminal state of a campaign, once. False when it was terminal
        already (a cancel came first)."""
        with self._tx() as c:
            row = c.execute("SELECT state FROM v1_campaigns WHERE campaign_id = ?",
                            (cid,)).fetchone()
            if row is None or row["state"] in TERMINAL:
                return False
            c.execute("UPDATE v1_campaigns SET state = ?, exit_code = ?, reason = ?, "
                      "inflight = 0 WHERE campaign_id = ?", (state, exit_code, reason, cid))
        return True

    def finish_submission(self, sid: str) -> Optional[Dict[str, Any]]:
        """When every campaign is terminal: the end state, once. None while
        a campaign still runs, or when the Submission ended already."""
        with self._tx() as c:
            sub = c.execute("SELECT state FROM v1_submissions WHERE id = ?", (sid,)).fetchone()
            rows = c.execute("SELECT campaign_id, state, exit_code, reason FROM v1_campaigns "
                             "WHERE submission_id = ? ORDER BY position", (sid,)).fetchall()
            if sub is None or sub["state"] in TERMINAL:
                return None
            if any(r["state"] not in TERMINAL for r in rows):
                return None
            states = {r["state"] for r in rows}
            state = ("succeeded" if states <= {"succeeded"} else
                     "cancelled" if "cancelled" in states else "failed")
            reason = next((r["reason"] for r in rows if r["reason"]), None)
            c.execute("UPDATE v1_submissions SET state = ?, ended_at = ?, reason = ? "
                      "WHERE id = ?", (state, _now(), reason, sid))
        return {"state": state, "reason": reason,
                "campaigns": {r["campaign_id"]: {"state": r["state"],
                                                 "exit_code": r["exit_code"]} for r in rows}}

    # -- notify --------------------------------------------------------------------------

    def set_notify(self, member: str, target: Dict[str, Any]) -> None:
        self._x("INSERT OR REPLACE INTO v1_notify (member, target_json) VALUES (?, ?)",
                (member, json.dumps(target)))

    def notify_target(self, member: str) -> Optional[Dict[str, Any]]:
        rows = self._q("SELECT target_json FROM v1_notify WHERE member = ?", (member,))
        return json.loads(rows[0]["target_json"]) if rows else None

    def unfetched(self) -> List[str]:
        """Campaign results of ended Submissions that no client listed for a
        Fetch and nobody cleaned (read by `hfim server install|update`)."""
        return [r["campaign_id"] for r in self._q(
            "SELECT c.campaign_id FROM v1_campaigns c JOIN v1_submissions s "
            "ON s.id = c.submission_id WHERE s.state IN ('succeeded', 'failed', 'cancelled') "
            "AND c.manifest_served = 0 AND c.deleted = 0 AND c.state = 'succeeded'")]

    def active(self) -> List[str]:
        return [r["id"] for r in self._q(
            "SELECT id FROM v1_submissions WHERE state NOT IN ('succeeded', 'failed', "
            "'cancelled') ORDER BY created_at")]
