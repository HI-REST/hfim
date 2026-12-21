# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An RTL campaign end to end, as a Server worker runs it: `run_golden
--backend rtl` then `run_campaign` in a campaign repository, on the real
hfim-sim-rtl image. A replayed fault list of known faults, and a seeded draw."""
import csv
import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

from tests.rtl_support import (ROOT, SUM_ELF, install_native, install_package, pin,
                                write_faultlist)

KNOWN = [(1, 300, "cpuregs[27]", 5), (2, 300, "cpuregs[14]", 4), (3, 300, "cpuregs[12]", 1),
         (4, 300, "reg_next_pc", 31)]


def _repo(tmp_path, **over):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-rtl-picorv32", "architecture": "riscv32"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "sum" / "build" / "sum_riscv32.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(SUM_ELF, elf)
    cfg = {"benchmark": "sum", "arch": "riscv32", "seed": 7, "num_injections": 4, "timeout": 60,
           "simulator": pin(), "simulator_backend": "rtl",
           "target_types": ["flop"], "target_elements": ["all"],
           "fault_model": "single_bit_flip",
           "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}
    cfg.update(over)
    (root / "campaigns" / "rtl.yaml").write_text(yaml.safe_dump(cfg))
    return root, elf


def _run(root, *argv):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    return subprocess.run([sys.executable, "-m", *argv], cwd=str(root), capture_output=True,
                          text=True, timeout=600, env=env)


def _campaign(root, elf):
    g = _run(root, "fim.scripts.run_golden", "sum", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    r = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert len(out) == 1, list((root / "results").iterdir())
    with open(out[0] / "injections.csv", newline="") as f:
        return out[0], list(csv.DictReader(f))


def test_replayed_known_faults(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, faultlist_csv="campaigns/faults.csv")
    write_faultlist(root / "campaigns" / "faults.csv", KNOWN)
    out, rows = _campaign(root, elf)
    assert [r["outcome"] for r in rows] == ["masked", "sdc", "timeout", "crash"]
    assert [r["target_name"] for r in rows] == [k[2] for k in KNOWN]
    assert rows[2]["hang_cutoff"] in ("True", "true", "1")
    for name in ("injections.csv", "faultlist.json", "metadata.json", "provenance.json",
                 "report.tsv", "results.txt"):
        assert (out / name).is_file(), name
    trace = json.loads((root / "golden" / "sum" / "trace.json").read_text()) \
        if (root / "golden" / "sum" / "trace.json").is_file() else None
    assert trace is None or trace["total_instructions"] == 851


def test_a_seeded_draw_runs_and_is_written_as_a_replayable_csv(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, num_injections=12, target_elements=["cpuregs", "reg_pc",
                                                                     "reg_next_pc", "cpu_state"])
    out, rows = _campaign(root, elf)
    assert len(rows) == 12
    assert {r["outcome"] for r in rows} <= {"masked", "sdc", "crash", "timeout", "detected"}
    drawn = list(csv.DictReader(open(out / "faultlist.csv")))
    assert [(d["target_name"], d["bit_position"], d["instruction_count"]) for d in drawn] == \
        [(r["target_name"], r["bit_position"], r["instruction_count"]) for r in rows]
    # fim_init's cycle to the cycle before the exit write (851): every fault lands.
    assert all(63 <= int(d["instruction_count"]) <= 850 for d in drawn)
    targets = json.loads((out / "rtl_targets.json").read_text())
    assert targets["window"] == [63, 850] and len(targets["sha256"]) == 64
    assert "infrastructure_failure" not in {r["outcome"] for r in rows}


def test_workers_give_the_same_rows(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    runs = {}
    for workers in (1, 3):
        root, elf = _repo(tmp_path / f"w{workers}", num_workers=workers,
                          faultlist_csv="campaigns/faults.csv")
        write_faultlist(root / "campaigns" / "faults.csv", KNOWN)
        _, rows = _campaign(root, elf)
        runs[workers] = [{k: v for k, v in r.items() if k not in ("timestamp", "execution_time")}
                         for r in rows]
    assert runs[1] == runs[3]
    assert [r["outcome"] for r in runs[3]] == ["masked", "sdc", "timeout", "crash"]


def test_a_server_account_runs_the_campaign(tmp_path, monkeypatch):
    """As a Server worker runs it: HFIM_RUNTIME=native in the account's
    environment, golden and campaign both on the package's native install."""
    install_native(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, faultlist_csv="campaigns/faults.csv")
    write_faultlist(root / "campaigns" / "faults.csv", KNOWN)
    out, rows = _campaign(root, elf)
    assert [r["outcome"] for r in rows] == ["masked", "sdc", "timeout", "crash"]
    traces = [json.loads(t.read_text()) for t in (root / "golden").rglob("trace.json")]
    assert traces and all(t["rtl"]["form"] == "native" for t in traces)


SAME = ("injection_id", "instruction_count", "target_name", "bit_position", "original_value",
        "faulty_value", "outcome", "exit_code", "hang_cutoff", "error_message")


def _every_index(root, n):
    """Each row alone, as Server Injection Jobs run them; the rows."""
    for i in range(n):
        r = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml",
                 "--inject-index", str(i), "--campaign-id", "fleet")
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    fleet = root / "results" / "fleet"
    rows = []
    for i in range(n):
        with open(fleet / "injections" / f"{i + 1:04d}" / "injections.csv", newline="") as f:
            got = list(csv.DictReader(f))
        assert len(got) == 1
        rows.append({k: got[0].get(k, "") for k in SAME})
    assert sorted(p.name for p in (fleet / "rtl_evidence").iterdir()) == \
        [f"injection_{i + 1:04d}.json" for i in range(n)]
    return fleet, rows


@pytest.mark.parametrize("form", ["docker", "native"])
def test_every_index_alone_gives_the_campaign_row(tmp_path, monkeypatch, form):
    """As a Server runs a campaign: one `run_campaign --inject-index I
    --campaign-id CID` per row, each regenerating the seeded draw. Every row
    is the one the whole campaign records at that index."""
    (install_package if form == "docker" else install_native)(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, num_injections=12, target_elements=["cpuregs", "reg_pc",
                                                                     "reg_next_pc", "cpu_state"])
    whole, rows = _campaign(root, elf)
    fleet, alone = _every_index(root, len(rows))
    # The campaign's CSV leaves out a column empty on every row.
    assert alone == [{k: r.get(k, "") for k in SAME} for r in rows]
    assert (fleet / "faultlist.csv").read_text() == (whole / "faultlist.csv").read_text()


def test_every_index_alone_replays_the_known_faults(tmp_path, monkeypatch):
    """The same on a Server account's native form, one row of each class."""
    install_native(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, faultlist_csv="campaigns/faults.csv")
    write_faultlist(root / "campaigns" / "faults.csv", KNOWN)
    _, rows = _campaign(root, elf)
    _, alone = _every_index(root, len(KNOWN))
    assert [r["outcome"] for r in alone] == ["masked", "sdc", "timeout", "crash"]
    assert alone == [{k: r.get(k, "") for k in SAME} for r in rows]


def test_a_memory_campaign_draws_the_elf_window_and_stops_early_alike(tmp_path, monkeypatch):
    """fault: memory with section: .rodata (the 32 integers sum reads), as a
    QEMU memory campaign states it: every row lands in the window, aligned,
    and the rows with the golden's checkpoints (early stop) are the rows
    from reset."""
    from tests.rtl_support import manifest
    if manifest().get("memory_faults") is not True:
        pytest.skip("needs a package that writes memory faults (hfim-sim-rtl 0.6.0)")
    install_native(tmp_path, monkeypatch)
    runs = {}
    for ck in (True, False):
        root, elf = _repo(tmp_path / str(ck), num_injections=40, target_types=None,
                          target_elements=None, fault="memory", section=".rodata",
                          memory_access_size=4, rtl_checkpoints=ck)
        out, rows = _campaign(root, elf)
        runs[ck] = [{k: v for k, v in r.items() if k not in ("timestamp", "execution_time")}
                    for r in rows]
    rows = runs[True]
    assert runs[True] == runs[False]
    assert {r["target_type"] for r in rows} == {"memory"}
    assert all(0x264 <= int(r["target_name"], 0) < 0x2e4 and int(r["target_name"], 0) % 4 == 0
               for r in rows)
    assert "infrastructure_failure" not in {r["outcome"] for r in rows}
    assert {"masked", "sdc"} <= {r["outcome"] for r in rows}
    targets = json.loads((out / "rtl_targets.json").read_text())
    assert targets["memory"]["start"] == "0x264" and targets["family"] == "memory"
