# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Per-injection expander + N-worker isolation + fan-in.

All over fakeredis -- no redis-server. The load-bearing claims:

  1. Expansion is by INDEX, not by re-derived fault. expand() yields one job
     per faultlist index [0, n); each job carries ONLY (campaign_id, index,
     config) -- no fault parameters. Fidelity comes from the worker running
     run_campaign.py --inject-index i, which regenerates the SAME faultlist
     the single-process run uses (base_campaign._generate_faultlist) and runs
     spec i. Index i here == index i there, so the parallel tally is
     byte-identical to single-process regardless of which worker ran which
     index. The expander draws no target/bit/seed of its own: a private PRNG
     would be a different stream than the campaign faultlist, so the fault
     would not match.
  2. enqueue_batch puts exactly n messages on campaign_jobs, even when the
     batch_size forces multiple pipeline flushes.
  3. Per-worker env overlays are collision-free: worker k owns
     distinct ports and a distinct scratch dir.
  4. Fan-in: N per-index one-row CSVs consolidate into one injections.csv
     (sorted by injection_id) + an outcome tally, and the ledger marks the
     campaign finished exactly once (record_run_and_check_complete).
  5. The gateway only expands when BOTH FIM_USE_QUEUE=1 and FIM_PARALLEL=1.
     With FIM_PARALLEL=0 the queued path stays single-job, and the inline
     path is untouched.
"""
import csv
import json
import os

import pytest

redis = pytest.importorskip("redis")
fakeredis = pytest.importorskip("fakeredis")

from hfim_server.api import expander  # noqa: E402
from fim.analysis import consolidate  # noqa: E402  (report shaping is core's schema)
from hfim_server.api.db import Ledger  # noqa: E402
from hfim_server.worker.agent import JOBS_STREAM, WorkerAgent, worker_env_overlay  # noqa: E402


@pytest.fixture
def client():
    return fakeredis.FakeStrictRedis()


# ---- expander: index-based, no fault fields --------------------------------

def test_expand_count_and_job_id_format():
    jobs = list(expander.expand("camp", 5, "/tmp/c.yaml"))
    assert len(jobs) == 5
    assert [j.job_id for j in jobs] == [f"camp-{i:08d}" for i in range(5)]
    assert all(j.campaign_id == "camp" for j in jobs)
    assert [j.injection_index for j in jobs] == list(range(5))


def test_expand_is_index_only_no_fault_fields():
    # The wire job carries no fault parameters -- fidelity is by index.
    wire = list(expander.expand("camp", 3, "/tmp/c.yaml", user="enrique"))[1].to_wire()
    assert wire == {
        "job_id": "camp-00000001",
        "campaign_id": "camp",
        "injection_index": 1,
        "config_path": "/tmp/c.yaml",
        "env": {},
        "user": "enrique",
    }
    assert "bit_position" not in wire and "seed" not in wire and "target" not in wire


def test_expand_is_deterministic_in_index():
    a = [j.to_wire() for j in expander.expand("camp", 20, "/tmp/c.yaml")]
    b = [j.to_wire() for j in expander.expand("camp", 20, "/tmp/c.yaml")]
    assert a == b


# ---- batch enqueue ---------------------------------------------------------

def test_enqueue_batch_count_matches(client):
    jobs = expander.expand("camp", 250, "/tmp/c.yaml")
    n = expander.enqueue_batch(client, jobs, batch_size=64)  # forces flushes
    assert n == 250
    assert client.xlen(JOBS_STREAM) == 250


def test_enqueue_batch_wire_shape_matches_single_job(client):
    jobs = list(expander.expand("camp", 3, "/tmp/c.yaml"))
    expander.enqueue_batch(client, jobs, batch_size=1000)
    entries = client.xrange(JOBS_STREAM)
    assert len(entries) == 3
    _id, fields = entries[0]
    # Same envelope key as the single-job enqueue: {"job": json}.
    payload = json.loads((fields.get(b"job") or fields.get("job")).decode())
    assert payload["job_id"] == "camp-00000000"
    assert payload["campaign_id"] == "camp"
    assert payload["injection_index"] == 0


# ---- fan-in: consolidation + completion detection --------------------------

def _write_index_row(out_dir, i, outcome):
    d = os.path.join(out_dir, "injections", str(i))
    os.makedirs(d, exist_ok=True)
    fields = ["injection_id", "target_name", "bit_position",
              "instruction_count", "outcome", "execution_time"]
    with open(os.path.join(d, "injections.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerow({"injection_id": i + 1, "target_name": "a0",
                    "bit_position": i, "instruction_count": 100 + i,
                    "outcome": outcome, "execution_time": "0.5"})


def test_consolidate_merges_sorted_with_tally(tmp_path):
    out = str(tmp_path)
    # write out of finish order on purpose
    _write_index_row(out, 0, "masked")
    _write_index_row(out, 2, "sdc")
    _write_index_row(out, 1, "masked")
    merged, tally, n = consolidate.consolidate(out)
    assert n == 3
    assert tally == {"masked": 2, "sdc": 1}
    rows = list(csv.DictReader(open(merged)))
    assert [int(r["injection_id"]) for r in rows] == [1, 2, 3]


def _write_full_index_row(out_dir, i, extra=None):
    """A per-index row carrying the full 38-ish schema, gem5 cols blank unless
    `extra` overrides them -- mirrors what InjectionResult.to_dict() emits."""
    d = os.path.join(out_dir, "injections", str(i))
    os.makedirs(d, exist_ok=True)
    base = {
        "injection_id": i + 1, "timestamp": "t", "instruction_count": 100 + i,
        "target_type": "memory", "target_name": "0x80000000",
        "original_value": "0x1", "faulty_value": "0x3", "bit_position": 1,
        "bit_positions": "", "outcome": "masked", "execution_time": "0.5",
        "error_message": "", "exit_code": 0, "timed_out": "False",
        "sdc_details": "", "state_match": "True",
        "cache_level": "", "set": "", "way": "", "block_offset": "",
        "dram_energy_J": "", "core_power_W": "",
    }
    base.update(extra or {})
    with open(os.path.join(d, "injections.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(base.keys()))
        w.writeheader()
        w.writerow(base)


def test_consolidate_prunes_empty_gem5_columns(tmp_path):
    out = str(tmp_path)
    # A pure-QEMU memory campaign: every gem5 cache/power column is blank.
    _write_full_index_row(out, 0)
    _write_full_index_row(out, 1)
    merged, _tally, _n = consolidate.consolidate(out)
    header = list(csv.DictReader(open(merged)).fieldnames)
    # Core columns survive even though some (sdc_details) are empty.
    assert "outcome" in header and "sdc_details" in header
    # Always-empty gem5 columns are gone.
    for gone in ("cache_level", "dram_energy_J", "core_power_W", "way"):
        assert gone not in header, f"{gone} should be pruned"


def test_consolidate_keeps_populated_gem5_columns(tmp_path):
    out = str(tmp_path)
    # A cache campaign: cache_level is populated, so it must survive.
    _write_full_index_row(out, 0, extra={"cache_level": "L1", "set": "5"})
    merged, _tally, _n = consolidate.consolidate(out)
    header = list(csv.DictReader(open(merged)).fieldnames)
    assert "cache_level" in header and "set" in header
    # A still-empty gem5 column is pruned even when a sibling one is kept.
    assert "dram_energy_J" not in header


def test_ledger_completion_fires_once():
    L = Ledger.open(":memory:")
    L.record_submit("cid", "enrique", "cfg", submitted=3)
    flags = [
        L.record_run_and_check_complete(f"cid-{i}", "cid", "masked")
        for i in range(3)
    ]
    # Only the LAST recorded run reports completion.
    assert flags == [False, False, True]


# ---- per-worker isolation ------------------------------------------

def test_worker_env_overlay_collision_free():
    o0 = worker_env_overlay(0)
    o1 = worker_env_overlay(1)
    assert o0["FIM_GDB_PORT"] != o1["FIM_GDB_PORT"]
    assert o0["FIM_QMP_PORT"] != o1["FIM_QMP_PORT"]
    assert o0["FIM_M5_PORT"] != o1["FIM_M5_PORT"]
    assert o0["FIM_WORKDIR"] != o1["FIM_WORKDIR"]
    assert o1["FIM_GDB_PORT"] == "20001"
    assert o1["FIM_WORKDIR"].endswith("worker-1")


def test_worker_consumer_names_distinct(client):
    a = WorkerAgent(client, worker_index=0)
    b = WorkerAgent(client, worker_index=3)
    assert a.consumer == "worker-0"
    assert b.consumer == "worker-3"
    assert a.consumer != b.consumer


# ---- gateway gating ---------------------------------------------

def _prime_preconditions(server, client, tmp_path, monkeypatch):
    """Make _parallel_preconditions_met() pass against fakeredis.

    The gateway only fans out when the queue+expander toggles are on AND the
    fleet is actually up: an enabled ledger, a reachable Redis, and a live
    consumer in the namespaced group. Tests must stand all three up or they
    only ever exercise the inline fall-back. We enable the ledger on a tmp DB,
    inject the fake Redis, and register one fresh consumer (idle ~0) in the
    group so xinfo_consumers reports a live worker."""
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(server, "LEDGER", Ledger.from_env())
    monkeypatch.setattr(server, "QUEUE", client)
    # Create the group + a live consumer so the preflight sees a worker.
    # xgroup_createconsumer registers a consumer with idle ~0 and leaves NO
    # stray job on the stream, so job counts below stay exact.
    from hfim_server.worker.agent import GROUP
    try:
        client.xgroup_create(JOBS_STREAM, GROUP, id="0", mkstream=True)
    except Exception:
        pass
    client.xgroup_createconsumer(JOBS_STREAM, GROUP, "worker-0")


def test_gateway_expands_when_flags_on_and_fleet_up(client, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    monkeypatch.setenv("FIM_PARALLEL", "1")
    _prime_preconditions(server, client, tmp_path, monkeypatch)

    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        f"campaign_name: c\nbenchmark: x\nnum_injections: 12\nseed: 5\n"
        f"fault_model: single_bit_flip\ntarget_types: [register]\n"
        f"target_registers: [a0]\ntimeout: 30\n"
        f"output_dir: {tmp_path / 'results'}\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("parallel") is True
    assert body.get("expanded") == 12
    assert client.xlen(JOBS_STREAM) == 12
    # cid follows the inline result-dir naming so the client download glob hits.
    assert body["campaign_id"].startswith("x_")


def test_gateway_no_injection_count_rejected_at_validation(client, tmp_path, monkeypatch):
    """A config with no injection count is rejected up front as a 400 by the
    submit-time validate_config gate, before any dispatch decision. (num_injections
    has no default and is required.) The student sees one clear error instead of a
    fan-out of 0 jobs that never completes, or N silently-failing worker jobs. So
    nothing lands on the stream and the campaign is never dispatched at all."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    monkeypatch.setenv("FIM_PARALLEL", "1")
    _prime_preconditions(server, client, tmp_path, monkeypatch)

    cfg = tmp_path / "c.yaml"
    cfg.write_text(  # no num_injections
        "campaign_name: c\nbenchmark: x\nseed: 5\nfault_model: single_bit_flip\n"
        "target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 400
    assert "num_injections" in resp.json().get("detail", "")
    assert client.xlen(JOBS_STREAM) == 0


def test_gateway_degrades_to_single_job_when_fleet_down(client, tmp_path, monkeypatch):
    """Both toggles on but NO live worker -> the expander fan-out is skipped
    and we degrade to the single-job queue path (one job, no
    'parallel'/'expanded' keys), NOT a fan-out nothing will consume. This is
    the guard that makes FIM_PARALLEL default-on safe: a campaign never lands
    as N jobs with zero workers to close the count."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    monkeypatch.setenv("FIM_PARALLEL", "1")
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(server, "LEDGER", Ledger.from_env())
    monkeypatch.setattr(server, "QUEUE", client)  # reachable, but no consumer

    cfg = tmp_path / "c.yaml"
    cfg.write_text("campaign_name: c\nbenchmark: x\nnum_injections: 12\nseed: 5\n"
                   "fault_model: single_bit_flip\ntarget_types: [register]\n"
                   "target_registers: [a0]\ntimeout: 30\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    body = resp.json()
    # No fleet -> NOT expanded and NOT queued at all; the inline subprocess
    # path runs it in-process. Nothing lands on the stream, so no job can hang.
    assert "parallel" not in body
    assert body.get("expanded") is None
    assert body.get("queued") is None
    assert client.xlen(JOBS_STREAM) == 0


def test_gateway_single_job_when_parallel_forced_off(client, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    monkeypatch.setenv("FIM_PARALLEL", "0")  # expander off: single-job queue path
    _prime_preconditions(server, client, tmp_path, monkeypatch)

    cfg = tmp_path / "c.yaml"
    cfg.write_text("campaign_name: c\nbenchmark: x\nnum_injections: 12\nseed: 5\n"
                   "fault_model: single_bit_flip\ntarget_types: [register]\n"
                   "target_registers: [a0]\ntimeout: 30\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    body = resp.json()
    # Single-job behaviour: one job, no parallel/expanded keys. (Fleet is up, so
    # the queue is used; the expander is off, so it is a single job.)
    assert "parallel" not in body
    assert client.xlen(JOBS_STREAM) == 1


def test_gateway_inline_untouched_when_queue_off(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.delenv("FIM_USE_QUEUE", raising=False)
    monkeypatch.setenv("FIM_PARALLEL", "1")  # ignored without the queue

    cfg = tmp_path / "c.yaml"
    cfg.write_text("campaign_name: c\nbenchmark: x\nnum_injections: 12\nseed: 5\n"
                   "fault_model: single_bit_flip\ntarget_types: [register]\n"
                   "target_registers: [a0]\ntimeout: 30\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    assert "parallel" not in resp.json()
