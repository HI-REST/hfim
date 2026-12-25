# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""SQLite ledger behind the gateway.

Offline. No real socket, no real campaign. Asserts the ledger schema,
that reads are user-scoped (one student never sees another's rows), that
the FIM_PERSIST=0 disabled ledger is a true no-op, and that submit/finish
drive the ledger lifecycle through the FastAPI app.
"""
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from hfim_server.api.db import Ledger  # noqa: E402


def _valid_config_path():
    """Write a throwaway config that passes the gateway's validate_config
    gate (it rejects an incomplete config with a 400 before dispatch),
    so these ledger tests exercise the lifecycle rather than the 400 path."""
    fd, cfg = tempfile.mkstemp(suffix=".yaml")
    os.write(fd, b"benchmark: stub\nseed: 42\nnum_injections: 1\n"
                 b"fault_model: single_bit_flip\ntarget_types:\n  - register\n"
                 b"auto_registers: true\ntimeout: 10\n")
    os.close(fd)
    return cfg


# ----- schema + PRAGMAs ------------------------------------------

def test_schema_three_tables():
    led = Ledger.open(":memory:")
    names = {
        r["name"]
        for r in led._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"campaigns", "runs", "audit_log"} <= names
    led.close()


def test_pragmas_set():
    led = Ledger.open(":memory:")
    # foreign_keys is the one PRAGMA that matters for correctness and is
    # queryable on :memory:. (journal_mode=WAL silently downgrades to
    # 'memory' for in-memory dbs, so we don't assert it here -- the live
    # gate on a real file does.)
    fk = led._conn.execute("PRAGMA foreign_keys").fetchone()[0]
    assert fk == 1
    led.close()


def test_wal_on_real_file(tmp_path):
    db = str(tmp_path / "fim.db")
    led = Ledger.open(db)
    mode = led._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    led.close()


# ----- lifecycle -------------------------------------------------

def test_submit_then_finish_lifecycle():
    led = Ledger.open(":memory:")
    led.record_submit("camp_a", "enrique", "benchmark: mmult\n", submitted=50)
    row = led.get_campaign("camp_a", "enrique")
    assert row["status"] == "running"
    assert row["submitted"] == 50
    assert row["finished_at"] is None

    led.record_finish("camp_a", rc=0, outcomes={"masked": 40, "sdc": 10},
                      completed=50)
    row = led.get_campaign("camp_a", "enrique")
    assert row["status"] == "done"
    assert row["completed"] == 50
    assert row["finished_at"] is not None
    led.close()


def test_finish_nonzero_rc_is_failed():
    led = Ledger.open(":memory:")
    led.record_submit("camp_b", "enrique", "x", submitted=1)
    led.record_finish("camp_b", rc=2)
    assert led.get_campaign("camp_b", "enrique")["status"] == "failed"
    led.close()


def test_record_run_increments_completed():
    led = Ledger.open(":memory:")
    led.record_submit("camp_c", "enrique", "x", submitted=3)
    led.record_run("camp_c-0001", "camp_c", outcome="masked", register="x5")
    led.record_run("camp_c-0002", "camp_c", outcome="sdc", register="x6")
    assert led.get_campaign("camp_c", "enrique")["completed"] == 2
    runs = led.list_runs("camp_c", "enrique")
    assert [r["outcome"] for r in runs] == ["masked", "sdc"]
    led.close()


# ----- FK self-heal when a run beats its campaign registration --

def test_record_run_before_submit_does_not_lose_run():
    """A worker recording a run before the campaign row is visible must
    NOT FK-fail and lose the injection. The run insert self-heals by
    ensuring the parent row (INSERT OR IGNORE) first."""
    led = Ledger.open(":memory:")
    # No record_submit yet - simulate the WAL/ordering race.
    led.record_run("camp_race-0001", "camp_race", outcome="sdc", register="x7")
    runs = led.list_runs("camp_race", "enrique")
    # The run survived (placeholder campaign has empty user; list_runs is
    # user-scoped, so query with the placeholder's empty user).
    runs_placeholder = led.list_runs("camp_race", "")
    assert [r["outcome"] for r in runs_placeholder] == ["sdc"]
    led.close()


def test_record_run_and_check_complete_before_submit():
    """Same self-heal for the parallel-path recorder. The auto-created
    placeholder has submitted=0, so 'am I last?' stays False (no
    premature consolidation)."""
    led = Ledger.open(":memory:")
    last = led.record_run_and_check_complete(
        "camp_race2-0001", "camp_race2", outcome="masked", register="x8")
    assert last is False  # submitted=0 placeholder -> never "last"
    assert [r["outcome"] for r in led.list_runs("camp_race2", "")] == ["masked"]
    led.close()


def test_submit_after_placeholder_upserts_real_values():
    """When record_submit runs after a worker auto-created a placeholder,
    it must upsert (not PRIMARY KEY conflict) and fill the real
    user/config/submitted while preserving the counted completed."""
    led = Ledger.open(":memory:")
    # Worker records a run first -> placeholder row (user='', submitted=0,
    # completed becomes 1).
    led.record_run("camp_up-0001", "camp_up", outcome="sdc", register="x9")
    # Gateway registration arrives late with the real values.
    led.record_submit("camp_up", "enrique", "benchmark: mmult\n", submitted=5)
    row = led.get_campaign("camp_up", "enrique")  # now user-scoped to enrique
    assert row is not None
    assert row["submitted"] == 5
    assert row["completed"] == 1  # the earlier run's increment survived
    assert row["status"] == "running"
    led.close()


# ----- user scoping ----------------------------------------------

def test_get_campaign_is_user_scoped():
    led = Ledger.open(":memory:")
    led.record_submit("camp_e", "enrique", "x", submitted=1)
    # claudia must not see enrique's campaign -- and a wrong owner looks
    # identical to a missing id (None), so existence cannot be probed.
    assert led.get_campaign("camp_e", "claudia") is None
    assert led.get_campaign("camp_e", "enrique") is not None
    led.close()


def test_list_campaigns_is_user_scoped():
    led = Ledger.open(":memory:")
    led.record_submit("camp_e", "enrique", "x", submitted=1)
    led.record_submit("camp_c", "claudia", "x", submitted=1)
    e = led.list_campaigns("enrique")
    c = led.list_campaigns("claudia")
    assert [r["id"] for r in e] == ["camp_e"]
    assert [r["id"] for r in c] == ["camp_c"]
    led.close()


def test_cancel_rejects_wrong_owner():
    led = Ledger.open(":memory:")
    led.record_submit("camp_e", "enrique", "x", submitted=1)
    assert led.mark_cancelling("camp_e", "claudia") is False
    assert led.get_campaign("camp_e", "enrique")["status"] == "running"
    assert led.mark_cancelling("camp_e", "enrique") is True
    assert led.get_campaign("camp_e", "enrique")["status"] == "cancelling"
    led.close()


def test_list_runs_is_user_scoped():
    led = Ledger.open(":memory:")
    led.record_submit("camp_e", "enrique", "x", submitted=1)
    led.record_run("camp_e-0001", "camp_e", outcome="masked")
    assert led.list_runs("camp_e", "claudia") == []
    assert len(led.list_runs("camp_e", "enrique")) == 1
    led.close()


# ----- audit log -------------------------------------------------

def test_audit_records_submit_and_cancel():
    led = Ledger.open(":memory:")
    led.record_submit("camp_e", "enrique", "x", submitted=1)
    led.mark_cancelling("camp_e", "enrique")
    rows = led._conn.execute(
        "SELECT user, action, campaign_id FROM audit_log ORDER BY ts ASC, rowid ASC"
    ).fetchall()
    actions = [(r["user"], r["action"], r["campaign_id"]) for r in rows]
    assert ("enrique", "submit", "camp_e") in actions
    assert ("enrique", "cancel", "camp_e") in actions
    led.close()


# ----- disabled ledger is a no-op --------------------------------------------

def test_disabled_ledger_is_noop():
    led = Ledger.disabled()
    assert led.enabled is False
    # Every write is a no-op; every read is empty. No exceptions.
    led.record_submit("camp_x", "enrique", "x", submitted=1)
    led.record_finish("camp_x", rc=0)
    led.record_run("camp_x-0001", "camp_x", outcome="masked")
    assert led.list_campaigns("enrique") == []
    assert led.get_campaign("camp_x", "enrique") is None
    assert led.list_runs("camp_x", "enrique") == []
    assert led.mark_cancelling("camp_x", "enrique") is False


def test_from_env_default_is_disabled(monkeypatch):
    monkeypatch.delenv("FIM_PERSIST", raising=False)
    assert Ledger.from_env().enabled is False
    monkeypatch.setenv("FIM_PERSIST", "0")
    assert Ledger.from_env().enabled is False


def test_from_env_persist_opens(monkeypatch, tmp_path):
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))
    led = Ledger.from_env()
    assert led.enabled is True
    led.close()


# ----- server integration ---------------------------------------

def test_server_persists_campaign_lifecycle(monkeypatch, tmp_path):
    """With FIM_PERSIST=1, a submit through the app writes a campaign row
    and the drain thread updates it to a terminal status."""
    pytest.importorskip("fastapi")
    monkeypatch.setenv("FIM_QUEUE_NS", "enrique")
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))

    import importlib
    import hfim_server.api.server as server
    importlib.reload(server)  # rebuild LEDGER from the patched env

    from fastapi.testclient import TestClient

    def fake_cmd(config_path, campaign_id=None):
        return [sys.executable, "-c", "print('done')"]
    monkeypatch.setattr(server, "_runner_cmd", fake_cmd)

    client = TestClient(server.app)
    cfg = _valid_config_path()
    try:
        r = client.post(
            "/v1/campaigns",
            json={"config_path": cfg, "user": "enrique", "submitted": 7},
        )
        assert r.status_code == 200
        cid = r.json()["campaign_id"]

        # Drain to completion via the stream, then check the ledger row.
        with client.stream("GET", f"/v1/campaigns/{cid}/stream") as s:
            "".join(chunk for chunk in s.iter_text())

        st = client.get(
            f"/v1/campaigns/{cid}/status", params={"user": "enrique"}
        )
        assert st.status_code == 200
        body = st.json()
        assert body["user"] == "enrique"
        assert body["submitted"] == 7
        assert body["status"] == "done"

        # Wrong owner cannot read it.
        assert client.get(
            f"/v1/campaigns/{cid}/status", params={"user": "claudia"}
        ).status_code == 404
    finally:
        os.unlink(cfg)

    # Restore default-disabled ledger for other tests.
    monkeypatch.delenv("FIM_PERSIST", raising=False)
    importlib.reload(server)


def test_server_default_does_not_persist(monkeypatch):
    """FIM_PERSIST unset: submit returns a campaign_id but writes no row."""
    pytest.importorskip("fastapi")
    monkeypatch.setenv("FIM_QUEUE_NS", "enrique")
    monkeypatch.delenv("FIM_PERSIST", raising=False)

    import importlib
    import hfim_server.api.server as server
    importlib.reload(server)
    assert server.LEDGER.enabled is False

    from fastapi.testclient import TestClient

    def fake_cmd(config_path, campaign_id=None):
        return [sys.executable, "-c", "print('hi')"]
    monkeypatch.setattr(server, "_runner_cmd", fake_cmd)

    client = TestClient(server.app)
    cfg = _valid_config_path()
    try:
        r = client.post(
            "/v1/campaigns",
            json={"config_path": cfg, "user": "enrique", "submitted": 7},
        )
        assert r.status_code == 200
        # list is empty because persistence is off.
        lst = client.get("/v1/campaigns", params={"user": "enrique"})
        assert lst.json()["campaigns"] == []
    finally:
        os.unlink(cfg)
