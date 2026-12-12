"""Round 9: the window and the first hit on a firmware boot.

Guests from the round 8 review, each read at the injection hook itself:

- FW_EXIT, a firmware boot (the ELF loaded as -device loader, with an exit
  device): the guest times visits 979 to 1000 with rdtime. The plugin's
  hold on hit 1000 sends it down the short path into fim_exit, which sets
  s2 = 1 and calls the target 100 more times. The plugin recorded
  "closed pc_hit 1000", but the final stop only checked it on a counted
  stop, and HFIM injected during shutdown (s0 = 1000, s2 = 1).
- FW_ENTRY, a firmware boot whose loader starts on the target, which is
  also fim_init: gdb counted from reset and stepped over the pending first
  hit unreported (s0 = 1001), and the plugin was not used at fim_init even
  when it counts that first visit.

Each must stop on hit K inside the window as the drawn fault, or be an
infrastructure failure with nothing injected.
"""
import subprocess
from pathlib import Path

import pytest

from fim.campaigns.base_campaign import (BaseCampaign, CampaignExecutionError,
                                         FaultSpec)
from tests import test_round7_evidence as live

K = 1000
COUNTS = {"pc_hit_trigger", "stop_witness", "pc_hit_count"}
OLDER = {"pc_hit_trigger", "stop_witness"}

FW_EXIT = r"""
.option norvc
.text
.globl _start, target, fim_init, fim_exit
_start:
    li s0, 0
    li s2, 0
    call fim_init
    li s1, 978
1:  call target
    bltu s0, s1, 1b
    rdtime s3
    li s1, 1000
2:  call target
    bltu s0, s1, 2b
    rdtime s4
    sub s4, s4, s3
    li t0, 3000
    bgeu s4, t0, end_work
    li s1, 1100
3:  call target
    bltu s0, s1, 3b
end_work:
    li a0, 0
    call fim_exit
target:
    addi s0, s0, 1
    ret
fim_init:
    ret
fim_exit:
    li s2, 1
    li s1, 100
4:  call target
    addi s1, s1, -1
    bnez s1, 4b
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
5:  j 5b
"""

FW_ENTRY = r"""
.option norvc
.text
.globl _start, fim_init, target, fim_exit
_start:
fim_init:
target:
    addi s0, s0, 1
    li s1, 1500
    bltu s0, s1, target
    li a0, 0
    call fim_exit
fim_exit:
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
1:  j 1b
"""


class _Hook(live._Reader):
    """Reads PC, s0 and s2 where the stop landed, and the plugin's record."""
    stops = []
    launches = []

    def _start_qemu_for_injection(self, **kw):
        super()._start_qemu_for_injection(**kw)
        type(self).launches.append(self.qemu.plugin_args or "")

    def inject_fault(self, target, fault_model, bit_position=None):
        w = getattr(self, "_stop_witness_path", None)
        type(self).stops.append(dict(
            pc=self.gdb.get_pc(), s0=self.gdb.read_register("s0"),
            s2=self.gdb.read_register("s2"),
            witness=Path(w).read_text().splitlines() if w and Path(w).exists() else []))
        return (0, 0, bit_position or 0)


def _firmware_row(tmp_path, monkeypatch, source, exit_device, features, register):
    from fim.core.gdb_controller import GDBController
    from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
    from fim.utils.elf_parser import ELFParser
    src = tmp_path / "fw.S"
    src.write_text(source)
    elf = tmp_path / "fw.elf"
    subprocess.run([live.GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                    "-o", str(elf), str(src)], check=True)
    parser = ELFParser(str(elf))
    pc = parser.get_symbol_address("target")
    board = tmp_path / "board.yaml"
    board.write_text("cpu:\n  clusters: 1\n  harts: 1\nemulation:\n"
                     f"  qemu_machine: virt\n  exit_device: {exit_device}\n")
    monkeypatch.setattr(BaseCampaign, "_bind_golden", lambda self: None)
    monkeypatch.setattr(BaseCampaign, "_launch_serial_feeder", lambda self: None)
    _Hook.stops, _Hook.launches = [], []
    c = live._campaign(tmp_path, monkeypatch, _Hook,
                       extra=f"firmware_path: {elf}\nboard_spec: {board}\n")
    assert c.campaign_spec.firmware_path
    gdb_port, qmp_port = alloc_free_port_pair()
    c.qemu = QEMUController(elf_path=str(elf), qemu_binary=live.QEMU,
                            firmware_path=str(elf), machine="virt", memory="64M",
                            gdb_port=gdb_port, qmp_port=qmp_port, num_cores=1)
    c.gdb = GDBController(live.GDB, port=gdb_port, timeout=5, mi_async=True)
    c.elf_parser = parser
    c.elf_path = str(elf)
    c._pc_trigger_plugin = live.PLUGIN
    c._qemu_sim_package = True
    c._plugin_features = set(features)
    c.golden_output = ""
    c.golden_execution_time = 1.0
    spec = FaultSpec(index=0, instruction_count=pc, target_type="register",
                     target_name=register, bit_position=7, hit_instance=K)
    try:
        return pc, c._run_single_injection_from_spec(spec)
    finally:
        c.qemu.stop()


def _same_fault_every_launch():
    """Every boot armed the drawn target and hit, on K itself."""
    first = _Hook.launches[0].split(",")[0] if _Hook.launches else None
    assert first and all(
        a.startswith(first + ",") and f"target_pc_hits={K}," in a
        for a in _Hook.launches), _Hook.launches


@pytest.mark.live_simulator
@live.live
def test_a_firmware_stop_after_the_window_closed_is_refused(tmp_path, monkeypatch):
    try:
        pc, result = _firmware_row(tmp_path, monkeypatch, FW_EXIT, "sifive_test",
                                   COUNTS, "x18")
    except CampaignExecutionError as e:
        # The hold on K sends this guest out of the window on every boot:
        # the same fault is refused each time, never injected or redrawn.
        assert "infrastructure failure" in str(e) and "window closed" in str(e), e
        assert _Hook.stops == []              # f181985: injected, s2 = 1
        _same_fault_every_launch()
        return
    assert (result.instruction_count, result.hit_instance) == (pc, K)
    assert [(s["pc"], s["s0"], s["s2"]) for s in _Hook.stops] == [(pc, K, 0)]


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("features", [COUNTS, OLDER], ids=["plugin", "older-plugin"])
def test_a_firmware_loader_that_starts_on_the_target_stops_on_hit_k(
        tmp_path, monkeypatch, features):
    pc, result = _firmware_row(tmp_path, monkeypatch, FW_ENTRY, "sifive_test",
                               features, "x8")
    assert result.error_message is None, result.error_message
    assert (result.instruction_count, result.hit_instance) == (pc, K)
    assert [(s["pc"], s["s0"]) for s in _Hook.stops] == [(pc, K)]   # 1001 before
    # The plugin counts the first visit at fim_init itself; an older one
    # leaves the target to gdb, which now counts the pending first hit.
    assert bool(_Hook.launches[0]) == ("pc_hit_count" in features)
