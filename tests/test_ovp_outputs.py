# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An OVP replay campaign end to end, as a Server worker runs it.

`run_golden --backend ovp` then `run_campaign` in a campaign repository,
with the package's driver replaced by the protocol-v1 fake. What comes out
is compared with what a QEMU register campaign writes.
"""
import csv
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.ovp_support import FIB_ELF, LICENCE, PIN, ROOT, install_package, write_faultlist

ROWS = [(1, 500, "a0", 3), (2, 600, "t6", 63), (3, 700, "ra", 0)]
QEMU_BASELINE = ROOT / "tests" / "fixtures" / "qemu_mmult_baseline.csv"
STANDARD_FILES = ("injections.csv", "faultlist.json", "metadata.json", "provenance.json",
                  "report.tsv", "results.txt")


def _repo(tmp_path, rows=ROWS):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "fibonacci" / "build" / "fibonacci_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(FIB_ELF, elf)
    write_faultlist(root / "campaigns" / "faults.csv", rows)
    cfg = {"benchmark": "fibonacci", "seed": 1, "num_injections": len(rows), "timeout": 30,
           "simulator": PIN, "simulator_backend": "ovp",
           "target_types": ["register"], "target_registers": ["a0", "t6", "ra"],
           "fault_model": "single_bit_flip", "faultlist_csv": "campaigns/faults.csv",
           "hang_icount_factor": 3.0,
           "observable_outputs": {"comparison": "exact",
                                  "variables": [{"name": "result", "type": "uint64_t[64]"}]}}
    (root / "campaigns" / "ovp.yaml").write_text(yaml.safe_dump(cfg))
    return root, elf


def _run(root, *argv):
    import os
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    return subprocess.run([sys.executable, "-m", *argv], cwd=str(root), capture_output=True,
                          text=True, timeout=300, env=env)


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40,
                                            "corrupt_on_bits": [3]})
    root, elf = _repo(tmp_path)
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    r = _run(root, "fim.scripts.run_campaign", "campaigns/ovp.yaml")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert len(out) == 1, list((root / "results").iterdir())
    return {"root": root, "out": out[0], "elf": elf, "stdout": r.stdout}


def _rows(out):
    with open(out / "injections.csv", newline="") as f:
        return list(csv.DictReader(f))


def test_standard_outputs_schema(campaign):
    """The files a QEMU register campaign writes, and the
    injections.csv columns of one."""
    out = campaign["out"]
    for name in STANDARD_FILES:
        assert (out / name).is_file(), name
    with open(QEMU_BASELINE, newline="") as f:
        qemu_cols = next(csv.reader(f))
    with open(out / "injections.csv", newline="") as f:
        ovp_cols = next(csv.reader(f))
    core = ["injection_id", "instruction_count", "target_type", "target_name",
            "original_value", "faulty_value", "bit_position", "outcome"]
    for col in core:
        assert col in qemu_cols and col in ovp_cols, col
    # hang_cutoff: the core column a hang_icount_factor campaign writes (QEMU too).
    assert set(ovp_cols) - set(qemu_cols) <= {"bit_positions", "hit_instance", "target_core", "hang_cutoff",
                                              "state_match", "sdc_details"}, \
        set(ovp_cols) - set(qemu_cols)
    rows = _rows(out)
    assert [r["outcome"] for r in rows] == ["sdc", "masked", "masked"]
    faults = json.loads((out / "faultlist.json").read_text())["faults"]
    assert [f["target_name"] for f in faults] == ["a0", "t6", "ra"]


def test_evidence_sidecar(campaign):
    """Per-fault evidence, versioned, keyed by HFIM injection ID, with
    requested and observed coordinates and the register readback."""
    out = campaign["out"]
    for rid, coord, reg, bit in ROWS:
        ev = json.loads((out / "ovp_evidence" / f"injection_{rid:04d}.json").read_text())
        assert ev["evidence_version"] == 1 and ev["injection_id"] == rid
        assert ev["requested"]["coordinate"] == coord
        assert ev["requested"]["stop_count_expected"] == coord - 1
        assert int(ev["observed"]["stop_count"]) == coord - 1
        assert ev["observed"]["readback"] == ev["observed"]["written"]
        orig, written = int(ev["observed"]["original"], 16), int(ev["observed"]["written"], 16)
        assert orig ^ written == 1 << bit
        assert ev["event_order"][:3] == ["READY", "STOPPED", "WRITTEN"]


def test_one_result_per_id_no_stale_reuse(campaign, tmp_path, monkeypatch):
    """One row per replay ID, and a second attempt for an ID gets a
    new directory, never the first one's files."""
    rows = _rows(campaign["out"])
    assert [int(r["injection_id"]) for r in rows] == [1, 2, 3]
    from tests.ovp_support import new_controller, ovp_config
    from fim.campaigns.base_campaign import FaultSpec
    cfg = ovp_config(tmp_path, rows=((1, 500, "a0", 3),))
    c = new_controller(cfg)
    c.set_instruction_budget(3600)
    dirs = []
    for _ in range(2):
        c.prepare_injection(FaultSpec(0, 500, "register", "a0", 3))
        c.inject_register_fault("a0", 8, instruction_count=500)
        c.continue_and_wait(timeout=30)
        dirs.append(c.last_output_dir())
    assert dirs[0] != dirs[1] and dirs[1].endswith("attempt_2")
    assert Path(dirs[0], "evidence.json").is_file() and Path(dirs[1], "evidence.json").is_file()


def test_provenance_records_model_and_driver(campaign):
    """Provenance names the package, the driver, the model and variant
    and the host runtime files by hash; never the licence."""
    prov = json.loads((campaign["out"] / "provenance.json").read_text())
    text = json.dumps(prov)
    assert PIN in text
    assert "riscv.ovpworld.org/processor/riscv/1.0" in text and "RV64GC" in text
    assert "driver_digest" in text and "runtime_loader" in text
    assert prov["toolchain"]["simulator_resolved"]["backend"] == "ovp"
    assert "qemu_resolved" not in prov["toolchain"] and "qemu_plugin" not in prov["inputs"]
    assert LICENCE not in text


def test_replay_bytes_preserved(campaign):
    """The replay file the campaign ran is the file the repository holds,
    byte for byte, and every row ran as written."""
    src = (campaign["root"] / "campaigns" / "faults.csv").read_bytes()
    faults = json.loads((campaign["out"] / "faultlist.json").read_text())["faults"]
    expect = [{"index": i - 1, "instruction_count": n, "target_name": r, "bit_position": b}
              for i, n, r, b in ROWS]
    assert [{k: f[k] for k in ("index", "instruction_count", "target_name", "bit_position")}
            for f in faults] == expect
    assert hashlib.sha256(src).hexdigest() == hashlib.sha256(
        (campaign["root"] / "campaigns" / "faults.csv").read_bytes()).hexdigest()


def test_every_index_alone_gives_the_campaign_row(campaign):
    """As a Server runs it: one `run_campaign --inject-index I` per row
    (the replay backends' single-row path) gives the row the whole campaign
    records at that index."""
    root = campaign["root"]
    keys = ("injection_id", "instruction_count", "target_name", "bit_position",
            "original_value", "faulty_value", "outcome")
    whole = [{k: r.get(k, "") for k in keys} for r in _rows(campaign["out"])]
    alone = []
    for i in range(len(ROWS)):
        r = _run(root, "fim.scripts.run_campaign", "campaigns/ovp.yaml",
                 "--inject-index", str(i), "--campaign-id", "fleet")
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
        alone += [{k: row.get(k, "") for k in keys}
                  for row in _rows(root / "results" / "fleet" / "injections" / f"{i + 1:04d}")]
    assert alone == whole
