# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The inverted cell with .stack-live, offline on the fake driver and the
inverted-stack witness; nothing here runs the licensed simulator."""
import csv
import json
import shutil

import yaml

from fim.campaigns.base_campaign import FaultSpec
from tests.ovp_support import FIX, PIN, install_package, new_controller, ovp_config
from tests.test_ovp_outputs import _run

ELF = FIX / "lswitness" / "lswitness.elf"
TOP, SP, INV = 0x800041f0, 0x800041d0, 0x80000018


def _golden():
    hits = {f"0x{INV + 4 * i:x}": 1 for i in range(80)}
    hits["0x80000198"] = 1
    return {"golden_count": 102, "init_count": 3, "window_hits": hits, "sp_min": f"0x{SP:x}",
            "sp": f"0x{SP:x}", "mem_bytes": "0000000000000000"}


def _campaign(tmp_path, monkeypatch, model, inverted, seed=5, n=6):
    install_package(tmp_path, monkeypatch, _golden())
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "lswitness" / "build" / "lswitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF, elf)
    cfg = {"benchmark": "lswitness", "seed": seed, "num_injections": n, "timeout": 30,
           "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
           "inject_at_symbol": "inv_point", "target_types": ["memory"], "memory_access_size": 8,
           "section": ".stack-live", "fault_model": model, "fault_persistence": "permanent",
           "hang_icount_factor": 3.0,
           "observable_outputs": {"comparison": "exact",
                                  "variables": [{"name": "obs", "type": "uint64_t[8]"}]}}
    if inverted:
        cfg["ovp_permanent_model"] = "inverted_cell"
    (root / "campaigns" / "ils.yaml").write_text(yaml.safe_dump(cfg))
    g = _run(root, "fim.scripts.run_golden", "lswitness", "--backend", "ovp",
             "--config", "campaigns/ils.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    r = _run(root, "fim.scripts.run_campaign", "campaigns/ils.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
    rows = list(csv.DictReader(open(out / "injections.csv", newline="")))
    sides = [json.loads((out / "ovp_evidence" / f"injection_{i:04d}.json").read_text())
             for i in range(1, n + 1)]
    return rows, sides


def test_generated_stack_live_inverted_cell(tmp_path, monkeypatch):
    """A generated breakpoint .stack-live campaign with the inverted
    cell sets up, draws placeholders over the static reservation, folds
    each into the live window at the stop (the injected address differs from
    the placeholder and lies in [sp, __stack_top)), stages a deferred address
    with the byte watch offset of the drawn bit; the stuck-at control draws
    the same rows and stages no watch."""
    inv_rows, inv = _campaign(tmp_path / "i", monkeypatch, "single_bit_flip", True)
    sa_rows, sa = _campaign(tmp_path / "s", monkeypatch, "stuck_at_1", False)
    for r, side in zip(inv_rows, inv):
        ph = int(side["requested"]["placeholder"], 16)
        addr = int(side["observed"]["address_injected"], 16)
        assert side["requested"]["address_rule"] == "live stack (deferred)"
        assert side["requested"]["persistence"] == "permanent (inverted cell)"
        assert ph != addr and SP <= addr < TOP and (addr - SP) % 8 == 0
        assert int(r["target_name"], 16) == addr
    assert [(r["target_name"], r["bit_position"]) for r in inv_rows] == \
        [(r["target_name"], r["bit_position"]) for r in sa_rows]
    assert any(int(r["bit_position"]) >= 8 for r in inv_rows)       # a bit outside byte 0

    install_package(tmp_path / "c", monkeypatch)
    for model, inverted, want in (("single_bit_flip", True, (5, 5)), ("stuck_at_1", False, None)):
        cfg = ovp_config(tmp_path / "c", elf=ELF, target_types=["memory"], target_registers=None,
                         memory_access_size=8, section=".stack-live", injection_mode="breakpoint",
                         fault_model=model, fault_persistence="permanent",
                         observable_outputs={"comparison": "exact",
                                             "variables": [{"name": "obs", "type": "uint64_t[8]"}]},
                         **({"ovp_permanent_model": "inverted_cell"} if inverted else {}))
        cfg.pop("faultlist_csv")
        c = new_controller(cfg)
        c.set_instruction_budget(4000)
        c.prepare_injection(FaultSpec(index=0, instruction_count=INV, target_type="memory",
                                      target_name="0x800022a0", bit_position=45))
        c.inject_memory_fault(0x800022a0, 1 << 45, size=8, instruction_count=INV)
        assert c._pending["addr"] == "deferred" and c._pending["placeholder"] == 0x800022a0
        assert c._pending.get("watch") == want
