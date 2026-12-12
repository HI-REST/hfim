"""Round 6: a refused PC-hit stop runs the same fault on gdb's exact count.

On a machine with several harts and no -icount, the plugin fires on hit K
and holds that hart, but another hart can take hit K+1 before the pause
lands. The witness refuses that stop, and a plain retry meets the same
race again. The same fault (PC, K, hart, target, bit) then runs on gdb's
ignore count, where every hit of the PC stops the whole machine, and the
row says so in stop_path.
"""
import os
import shutil
import subprocess
from unittest.mock import Mock, patch

import pytest

from fim.campaigns.base_campaign import (BaseCampaign, CampaignExecutionError,
                                         FaultSpec, InjectionResult)

REFUSED = ("infrastructure failure: stop off target at hit 12000 of 0x800000a0: "
           "the target PC was hit again (hit 12001) before the pause took effect")


def _campaign(tmp_path, monkeypatch, cls, extra=""):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"""
benchmark: "test_benchmark"
injection_mode: "breakpoint"
seed: 42
num_injections: 1
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 2
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/gdb"
output_dir: "results"
{extra}""")
    elf = tmp_path / "build" / "test_benchmark" / "bin"
    elf.mkdir(parents=True)
    (elf / "test_benchmark.elf").write_bytes(b"\x7fELF")
    monkeypatch.chdir(tmp_path)
    with patch('fim.campaigns.base_campaign.QEMUController'), \
            patch('fim.campaigns.base_campaign.GDBController'), \
            patch('fim.campaigns.base_campaign.CheckpointManager'):
        c = cls(str(cfg))
        c.setup()
    return c


class _Flip(BaseCampaign):
    def inject_fault(self, target, fault_model, bit_position=None):
        return (0, 1, bit_position or 0)

    def _select_injection_target(self):
        return ("register", "x10")


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    return _campaign(tmp_path, monkeypatch, _Flip)


def _drive(campaign, monkeypatch, outcomes):
    """Run one faultlist row; outcomes[i] is what attempt i's arrival does
    (None = arrives, else the error it raises). Returns the result and the
    pc_hit each attempt's QEMU was started with."""
    started = []

    def start(**kw):
        started.append(kw.get("pc_hit"))
        # What _arm_pc_hit_trigger leaves behind: a trigger only for a PC hit.
        campaign._pc_trigger_path = "/tmp/t" if kw.get("pc_hit") else None

    def to_point(instruction_count, hit_instance):
        err = outcomes[len(started) - 1]
        if err:
            raise CampaignExecutionError(err)

    monkeypatch.setattr(campaign, "_start_qemu_for_injection", start)
    for step in ("_connect_gdb_for_injection", "_restore_checkpoint",
                 "_launch_serial_feeder", "_stop_serial_feeder"):
        monkeypatch.setattr(campaign, step, Mock())
    monkeypatch.setattr(campaign, "_execute_to_injection_point", to_point)
    campaign.gdb.continue_execution.return_value = "qemu-exited"
    campaign.qemu.get_exit_status.return_value = (True, 0)
    campaign.qemu.get_uart_output.return_value = "done\n"
    campaign.qemu.qemu_error_line.return_value = None
    campaign.qemu.hang_cutoff_reported.return_value = False
    result = campaign._run_single_injection_from_spec(
        FaultSpec(index=0, instruction_count=0x800000a0, target_type="register",
                  target_name="x31", bit_position=7, hit_instance=12000))
    return result, started


def test_a_refused_pc_hit_stop_runs_the_same_fault_on_gdbs_count(campaign, tmp_path, monkeypatch):
    result, started = _drive(campaign, monkeypatch, [REFUSED, None])
    # Same PC and K, plugin first, then gdb's count (no PC-hit trigger).
    assert started == [(0x800000a0, 12000), None]
    assert result.error_message is None
    assert (result.instruction_count, result.hit_instance, result.bit_position) == (0x800000a0, 12000, 7)
    assert result.stop_path == "gdb_ignore_count"
    assert result.to_dict()["stop_path"] == "gdb_ignore_count"
    note = next(tmp_path.rglob("infra_diagnostics/injection_0001.txt")).read_text()
    assert "hit 12001" in note and "gdb_ignore_count" in note


def test_a_row_on_the_usual_path_has_no_stop_path(campaign, monkeypatch):
    result, started = _drive(campaign, monkeypatch, [None])
    assert started == [(0x800000a0, 12000)]
    assert result.stop_path == "" and result.to_dict()["stop_path"] == ""


def test_the_exact_path_keeps_the_fault_instead_of_redrawing_it(campaign, monkeypatch):
    # A dead-code miss on the usual path redraws the address; on the exact
    # path the fault's identity is kept and the row is an infrastructure failure.
    with pytest.raises(CampaignExecutionError,
                       match="infrastructure failure: the exact stop path"):
        _drive(campaign, monkeypatch, [
            REFUSED, "Arrival window ended without hitting breakpoint at 0x800000a0 (K=12000)"])


def test_a_failure_on_the_exact_path_is_not_retried(campaign, monkeypatch):
    with pytest.raises(CampaignExecutionError, match="infrastructure failure: GDB rejected"):
        _drive(campaign, monkeypatch, [
            REFUSED, "infrastructure failure: GDB rejected the resume (-exec-continue)", None])


def test_a_firmware_boot_keeps_the_plain_retry(tmp_path, monkeypatch):
    # There gdb counts from reset, not from fim_init like the plugin, so its
    # count would not be the same hit: no fallback, the refusal stands.
    import dataclasses
    c = _campaign(tmp_path, monkeypatch, _Flip)
    spec = dataclasses.replace(c.campaign_spec, firmware_path="fw.elf")
    monkeypatch.setattr(_Flip, "campaign_spec", property(lambda self: spec), raising=False)
    with pytest.raises(CampaignExecutionError, match="stop off target"):
        _drive(c, monkeypatch, [REFUSED, REFUSED, REFUSED])


@pytest.mark.parametrize("exact", (False, True))
def test_the_exact_path_budgets_for_every_hit(campaign, monkeypatch, exact):
    from fim.campaigns.base_campaign import EXACT_STOP_SECONDS_PER_HIT
    monkeypatch.setattr(campaign, "_run_to_window_start", lambda timeout: None)
    campaign._pc_trigger_path = None
    campaign._exact_stop = exact
    campaign.gdb.set_breakpoint.return_value = 1
    campaign.gdb.continue_execution.return_value = "breakpoint-hit"
    campaign.gdb.get_pc.return_value = 0x800000a0
    campaign._execute_to_injection_point_breakpoint(0x800000a0, 200000)
    timeout = campaign.gdb.continue_execution.call_args.kwargs["timeout"]
    if exact:
        assert timeout >= 200000 * EXACT_STOP_SECONDS_PER_HIT
    else:
        assert timeout < 200000 * EXACT_STOP_SECONDS_PER_HIT


@pytest.mark.parametrize("pc_hit", (True, False))
def test_a_machine_that_exits_during_the_pause_is_an_off_target_pc_hit_stop(
        campaign, tmp_path, pc_hit):
    # The plugin holds the hart that took hit K; another hart runs the
    # program to its end and QEMU exits while the QMP stop is on its way.
    trigger = tmp_path / "fim_pc_x.trigger"
    trigger.write_text("pc_hit 12000\n")
    campaign._pc_trigger_path = str(trigger) if pc_hit else None
    campaign._stop_witness_path = None
    campaign.qemu.pause_vm.side_effect = OSError("[Errno 104] Connection reset by peer")
    campaign.qemu.get_exit_status.side_effect = [(False, None), (True, 0)]
    with pytest.raises(CampaignExecutionError) as e:
        campaign._run_to_plugin_trigger(str(trigger), 2, "hit 12000 of 0x800000a0")
    if pc_hit:
        assert "stop off target" in str(e.value) and "exited (code=0)" in str(e.value)
    else:
        assert str(e.value).startswith("Program exited (code=0) between trigger and pause")


def test_an_empty_stop_path_column_is_pruned():
    from fim.analysis.consolidate import prune_empty_columns
    rows = [InjectionResult(1, 0, "register", "x1", 0, 1, 0).to_dict()]
    assert "stop_path" not in prune_empty_columns(list(rows[0]), rows)
    rows[0]["stop_path"] = "gdb_ignore_count"
    assert "stop_path" in prune_empty_columns(list(rows[0]), rows)


# ---- two harts on one loop, real QEMU, gdb and plugin ---------------------------

QEMU = os.environ.get("HFIM_TEST_QEMU", "/opt/qemu/bin/qemu-system-riscv64")
PLUGIN = os.environ.get("HFIM_TEST_ICOUNT_PLUGIN", "")
GDB = shutil.which("gdb-multiarch")
GCC = shutil.which("riscv64-unknown-elf-gcc")
K = 12000

# Both harts run the same loop. Hart 1 starts it only once hart 0 has
# passed fim_init, so every hit counted from fim_init is one increment of
# s0 on one hart: at the stop on hit K+1, before it executes, s0 of hart 0
# plus s0 of hart 1 is exactly K. The target is not the loop's first
# instruction, so the pause at a block end never lands on it.
TWO_HARTS = r"""
.option norvc
.text
.globl _start
_start:
    csrr t0, mhartid
    li s0, 0
    li s1, 400000
    bnez t0, wait
    call fim_init
    la t1, go
    li t2, 1
    sd t2, 0(t1)
    j loop
wait:
    la t1, go
1:  ld t2, 0(t1)
    beqz t2, 1b
loop:
    addi s1, s1, -1
.globl target
target:
    addi s0, s0, 1
    bnez s1, loop
    csrr t0, mhartid
    bnez t0, park
    li t0, 0x10000000
    li t1, 79
    sb t1, 0(t0)
    li t1, 75
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
    call fim_exit
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
park:
    j park
.globl fim_init
fim_init:
    ret
.globl fim_exit
fim_exit:
    ret
.data
.align 3
go: .dword 0
"""


class _Ordinal(BaseCampaign):
    """Reads where the stop landed instead of flipping a bit."""
    reached = None

    def inject_fault(self, target, fault_model, bit_position=None):
        s0 = []
        for hart in range(2):
            self.gdb.select_hart(hart)
            s0.append(self.gdb.read_register("s0"))
        self.gdb.select_hart(0)
        type(self).reached = s0
        return (0, 0, bit_position or 0)

    def _select_injection_target(self):
        return ("register", "x31")


@pytest.mark.live_simulator
@pytest.mark.skipif(not (os.path.exists(QEMU) and GCC and GDB and os.path.exists(PLUGIN)),
                    reason="needs QEMU, gdb-multiarch, riscv64-unknown-elf-gcc and "
                           "HFIM_TEST_ICOUNT_PLUGIN (a plugin with stop_witness)")
def test_two_harts_on_one_loop_reach_the_drawn_hit_and_give_a_valid_row(tmp_path, monkeypatch):
    from fim.core.gdb_controller import GDBController
    from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
    from fim.utils.elf_parser import ELFParser
    src = tmp_path / "two.S"
    src.write_text(TWO_HARTS)
    elf = tmp_path / "two.elf"
    subprocess.run([GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                    "-o", str(elf), str(src)], check=True)
    parser = ELFParser(str(elf))
    pc = parser.get_symbol_address("target")

    # The campaign's Golden is the test's own: the guest prints OK and exits.
    monkeypatch.setattr(BaseCampaign, "_bind_golden", lambda self: None)
    c = _campaign(tmp_path, monkeypatch, _Ordinal, extra="num_cores: 2\ntarget_core: 0\n")
    gdb_port, qmp_port = alloc_free_port_pair()
    c.qemu = QEMUController(elf_path=str(elf), qemu_binary=QEMU, cpu="rv64", memory="64M",
                            gdb_port=gdb_port, qmp_port=qmp_port, num_cores=2)
    c.gdb = GDBController(GDB, port=gdb_port, timeout=5, mi_async=True)
    c.elf_parser = parser
    c.elf_path = str(elf)
    c._pc_trigger_plugin = PLUGIN
    c._qemu_sim_package = False
    c._plugin_features = {"pc_hit_trigger", "stop_witness"}
    c._gdb_elf_arg = lambda: str(elf)
    c.golden_output = "OK\n"
    c.golden_execution_time = 1.0
    monkeypatch.setattr(BaseCampaign, "_launch_serial_feeder", lambda self: None)
    try:
        result = c._run_single_injection_from_spec(
            FaultSpec(index=0, instruction_count=pc, target_type="register",
                      target_name="x31", bit_position=7, hit_instance=K))
    finally:
        c.qemu.stop()
    assert result.error_message is None, result.error_message
    assert sum(_Ordinal.reached) == K, _Ordinal.reached
    assert result.actual_pc == pc
    assert result.stop_path == "gdb_ignore_count"
    from fim.analysis.classifier import OutcomeClassifier
    assert OutcomeClassifier(golden_output="OK\n").classify(
        result.timed_out, bool(result.crashed), result.uart_output,
        exit_code=result.exit_code).value == "masked", (result.uart_output, result.exit_code)
