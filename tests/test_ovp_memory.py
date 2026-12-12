# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP memory faults, offline on the protocol-2 fake driver; nothing here
runs the licensed simulator."""
import csv
import json
import os
import re
import shutil
from pathlib import Path

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import PlanRefused
from fim.core.ovp_protocol import ProtocolError, bytes_from_word, run_attempt, word_from_bytes
from fim.core.ovp_simulator import OVPSetupError
from tests.ovp_support import (
    FIX, PIN, driver_source, install_package, new_controller, ovp_config, set_scenario,
)
from tests.test_ovp_outputs import _run

MEMWITNESS = FIX / "memwitness" / "memwitness.elf"
SRC, RESULT, TGT = 0x80000050, 0x80000060, 0x80000020
SRC_BYTES = "8877665544332211"


def _mem_config(tmp_path, rows, size=8, **over):
    cfg = ovp_config(tmp_path, elf=MEMWITNESS, rows=((1, 7, "a0", 0),),
                     target_types=["memory"], memory_access_size=size,
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "result", "type": "uint64_t"}]})
    path = tmp_path / "mem.csv"
    lines = ["injection_id,instruction_count,target_type,target_name,bit_position,bit_positions"]
    lines += [f"{i},{n},memory,0x{a:x},{b},{bp}" for i, n, a, b, bp in rows]
    path.write_text("\n".join(lines) + "\n")
    cfg["faultlist_csv"] = str(path)
    cfg.update(over)
    return cfg


def _specs(rows, size=8):
    out = []
    for i, n, a, b, bp in rows:
        out.append(FaultSpec.from_csv_row(
            {"injection_id": str(i), "instruction_count": str(n), "target_type": "memory",
             "target_name": f"0x{a:x}", "bit_position": str(b), "bit_positions": bp},
            memory_bits=8 * size))
    return out


def test_memory_plan_refusals(tmp_path, monkeypatch):
    """Rows outside RAM or outside the stated section/variable, bits
    beyond the word, and the keys the backend does not honour are refused
    before any run; rows inside are accepted."""
    from fim.utils.config import ConfigValidationError, validate_config
    install_package(tmp_path, monkeypatch)
    c = new_controller(_mem_config(tmp_path, [(1, 7, SRC, 0, "")]))
    assert c.check_replay(_specs([(1, 7, SRC, 0, ""), (2, 10, TGT, 20, "")], 4)) \
        == [f"0x{SRC:x}", f"0x{TGT:x}"]
    with pytest.raises(PlanRefused, match="outside the board's RAM"):
        c.check_replay(_specs([(1, 7, 0x1000, 0, "")]))

    data = new_controller(_mem_config(tmp_path, [(1, 7, SRC, 0, "")], section=".data"))
    assert data.memory_region() == (SRC, SRC + 8)
    with pytest.raises(PlanRefused, match="outside the campaign's memory region"):
        data.check_replay(_specs([(1, 7, RESULT, 0, "")]))           # .bss, not .data

    var = new_controller(_mem_config(tmp_path, [(1, 7, SRC, 0, "")], target_variable="src"))
    assert var.memory_region() == (SRC, SRC + 8)
    with pytest.raises(PlanRefused, match="outside the campaign's memory region"):
        var.check_replay(_specs([(1, 7, SRC + 4, 0, "")]))           # 4+8 past src

    rng = new_controller(_mem_config(tmp_path, [(1, 7, SRC, 0, "")],
                                     memory_start=hex(SRC), memory_end=hex(SRC + 8)))
    assert rng.memory_region() == (SRC, SRC + 8)

    with pytest.raises(ValueError, match="outside the 1-byte access"):
        _specs([(1, 7, SRC, 8, "")], size=1)                        # the shared parser's cap
    for over, needle in (({"memory_random_fallback": True}, "memory_random_fallback"),
                         # QEMU's rule: memory_per_core with one hart is refused
                         ({"memory_per_core": True, "memory_start": hex(SRC),
                           "memory_end": hex(SRC + 8)}, "memory_per_core needs num_cores > 1")):
        with pytest.raises(ConfigValidationError, match=needle):
            validate_config(_mem_config(tmp_path, [(1, 7, SRC, 0, "")], **over))


def test_memory_exchange_and_matching(tmp_path, monkeypatch):
    """The memory exchange carries bytes; the host writes
    apply_fault_mask(le(bytes)) as bytes and resumes only on a full match."""
    paths = install_package(tmp_path, monkeypatch, {"mem_bytes": SRC_BYTES})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    fault = {"id": 1, "target": "mem", "addr": SRC, "size": 8, "coord": 7}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask("single_bit_flip", o, 1))
    assert att.stopped["bytes"] == SRC_BYTES and att.aborted_reason is None
    assert att.requested_bytes == "8977665544332211" == att.written["bytes"] == att.written["readback"]
    assert att.end["injected"] == "1"
    for bad, needle in (({"written_bytes_xor": "0100000000000000"}, "not the requested"),
                        ({"readback_bytes_xor": "0000000000000080"}, "readback differs"),
                        ({"written_addr": "0x80000058"}, "WRITTEN for memory")):
        set_scenario(tmp_path, monkeypatch, dict({"mem_bytes": SRC_BYTES}, **bad))
        att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                          write_value=lambda o: apply_fault_mask("single_bit_flip", o, 1))
        assert needle in att.aborted_reason and att.end["injected"] == "0", bad


@pytest.mark.parametrize("size,before,bit,after", [
    (1, "88", 7, "08"),
    (2, "6655", 0, "6755"),
    (4, "44332211", 31, "443322 91".replace(" ", "")),
    (8, SRC_BYTES, 0, "8977665544332211"),
])
def test_little_endian_words(size, before, bit, after):
    """The word is the little-endian integer of the bytes; the bytes
    written are the little-endian encoding of the faulted word."""
    word = word_from_bytes(before, size)
    assert word == int.from_bytes(bytes.fromhex(before), "little")
    assert bytes_from_word(apply_fault_mask("single_bit_flip", word, 1 << bit), size) == after
    with pytest.raises(ProtocolError, match="bytes reported"):
        word_from_bytes(before + "00", size)


def test_driver_flushes_and_speaks_v2():
    """The driver flushes after every memory write and speaks
    protocol 2."""
    src = driver_source()
    assert int(re.search(r"#define PROTOCOL_VERSION (\d+)", src).group(1)) >= 2
    write_then_flush = re.search(r"memWrite\(memAddr[^\n]*\n\s*opProcessorFlush\(cpu, memAddr,",
                                 src)
    assert write_then_flush, "opProcessorFlush must follow the memory write"


def test_protocol_1_refuses_memory_faults(tmp_path, monkeypatch):
    """A protocol-1 driver is refused for a memory fault, and a
    protocol-1 package cannot set up a memory campaign."""
    paths = install_package(tmp_path, monkeypatch, {"protocol": 1})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    with pytest.raises(ProtocolError, match="memory faults need driver protocol 2"):
        run_attempt(argv, dict(os.environ), str(tmp_path), 30,
                    fault={"id": 1, "target": "mem", "addr": SRC, "size": 8, "coord": 7},
                    write_value=lambda o: o)
    install_package(tmp_path / "v1", monkeypatch, {"protocol": 1}, version="0.1.0")
    with pytest.raises(OVPSetupError, match="memory faults need hfim-sim-ovp >= 0.2.0"):
        new_controller(_mem_config(tmp_path / "v1", [(1, 7, SRC, 0, "")],
                                   simulator="hfim-sim-ovp@0.1.0"))


def test_a_v1_package_keeps_running_register_campaigns(tmp_path, monkeypatch):
    """A campaign pinned to hfim-sim-ovp@0.1.0 (protocol 1, registers)
    runs unchanged on this core: its records carry no target field."""
    from tests.test_ovp_driver_protocol import _inject
    install_package(tmp_path, monkeypatch, {"protocol": 1}, version="0.1.0")
    c = new_controller(ovp_config(tmp_path, simulator="hfim-sim-ovp@0.1.0"))
    run = _inject(c, 0, "a0", 8, 500)
    assert run.completed and run.error_message is None
    assert run.stats["ovp"]["ready"]["protocol"] == "1"
    assert "target" not in run.stats["ovp"]["stopped"]


def _mem_repo(tmp_path, rows):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "memwitness" / "build" / "memwitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(MEMWITNESS, elf)
    lines = ["injection_id,instruction_count,target_type,target_name,bit_position,bit_positions"]
    lines += [f"{i},{n},memory,0x{a:x},{b},{bp}" for i, n, a, b, bp in rows]
    (root / "campaigns" / "mem.csv").write_text("\n".join(lines) + "\n")
    (root / "campaigns" / "mem.yaml").write_text(yaml.safe_dump({
        "benchmark": "memwitness", "seed": 1, "num_injections": len(rows), "timeout": 30,
        "simulator": PIN, "simulator_backend": "ovp", "target_types": ["memory"],
        "memory_access_size": 8, "fault_model": "single_bit_flip",
        "memory_start": "0x80000000", "memory_end": "0x80000058",
        "faultlist_csv": "campaigns/mem.csv", "hang_icount_factor": 3.0,
        "observable_outputs": {"comparison": "exact",
                               "variables": [{"name": "result", "type": "uint64_t"}]}}))
    return root, elf


def test_memory_outputs(tmp_path, monkeypatch):
    """Memory rows give the QEMU memory CSV columns (target_type
    memory, target_name the address, original/faulty the word) and a sidecar
    with address, size and the bytes before, requested, written and read
    back; a multi-bit row in two bytes changes exactly those bits."""
    install_package(tmp_path, monkeypatch, {"golden_count": 13, "init_count": 3,
                                            "mem_bytes": SRC_BYTES})
    root, elf = _mem_repo(tmp_path, [(1, 7, SRC, 0, ""), (2, 7, SRC, 0, "0;12")])
    g = _run(root, "fim.scripts.run_golden", "memwitness", "--backend", "ovp",
             "--config", "campaigns/mem.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    r = _run(root, "fim.scripts.run_campaign", "campaigns/mem.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
    rows = list(csv.DictReader(open(out / "injections.csv", newline="")))
    assert [r["target_type"] for r in rows] == ["memory", "memory"]
    assert rows[0]["target_name"] == f"0x{SRC:x}"
    assert int(rows[0]["original_value"], 16) == 0x1122334455667788
    assert int(rows[0]["faulty_value"], 16) == 0x1122334455667789
    assert int(rows[1]["faulty_value"], 16) == 0x1122334455666789     # bits 0 and 12
    ev = json.loads((out / "ovp_evidence" / "injection_0002.json").read_text())
    assert ev["requested"]["target"] == "memory" and ev["requested"]["size"] == 8
    before = bytes.fromhex(ev["observed"]["bytes_before"])
    written = bytes.fromhex(ev["observed"]["bytes_written"])
    changed = [i for i in range(8) if before[i] != written[i]]
    assert changed == [0, 1]                                         # two bytes only
    assert written.hex() == ev["observed"]["requested_bytes"] == ev["observed"]["readback"]
    assert written.hex() == "8967665544332211"                      # neighbours intact
