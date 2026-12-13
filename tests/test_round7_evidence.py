"""Round 7: a counted PC-hit stop, certified from the plugin's record.

With plugin feature pc_hit_count the plugin fires PC_HIT_COUNT_MARGIN hits
before the drawn hit K and records every later hit up to K, on every hart;
while it holds the hart that fired, a hart that takes a later hit waits.
gdb counts the hits that remain from the exact count at the pause, and the
row is injected only where the record says K hits were taken, none past
it, with the stopped PC on the target. Anything else is refused and run
again, then on gdb's own count (gdb_ignore_count), never redrawn.

The pause can also land with the hart on the target itself (a loop head at
the end of a block). gdb steps the hart it resumes over a breakpoint at its
own PC without counting it, so a breakpoint set there stopped a hit late:
s0 12001 for hit 12000 in the loop below. That stop is now the injection
point itself.
"""
import os
import subprocess
import tempfile
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from fim.campaigns import base_campaign as bc
from fim.campaigns.base_campaign import (BaseCampaign, CampaignExecutionError,
                                         FaultSpec, PC_HIT_COUNT_MARGIN)
from tests.test_round6_evidence import (GCC, GDB, PLUGIN, QEMU, REFUSED, TWO_HARTS,
                                  _campaign, _Flip)

PC = 0x800000a0
K = 12000


# -- arming -----------------------------------------------------------------

def _armer(features, firmware=None):
    elf = MagicMock()
    elf.has_symbol.return_value = False
    c = SimpleNamespace(
        config={}, qemu=SimpleNamespace(plugin_path=None, plugin_args=""),
        elf_parser=elf, logger=MagicMock(), _pc_trigger_plugin="/q/p.so",
        _pc_trigger_path=None, _qemu_sim_package=True, _plugin_features=set(features),
        campaign_spec=SimpleNamespace(firmware_path=firmware))
    c._stop_witness_arg = MethodType(BaseCampaign._stop_witness_arg, c)
    c._trigger_file = MethodType(BaseCampaign._trigger_file, c)
    return c


@pytest.fixture(autouse=True)
def _trigger_dirs_in_tmp_path(tmp_path, monkeypatch):
    # The arming code makes its private marker directory with mkdtemp; keep
    # it under this test's tmp_path so no hfim-triggers-* directory is left.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def test_a_plugin_that_counts_fires_a_margin_early_and_records_up_to_k():
    c = _armer({"pc_hit_trigger", "stop_witness", "pc_hit_count"})
    BaseCampaign._arm_pc_hit_trigger(c, (PC, K))
    assert f"target_pc_hits={K - PC_HIT_COUNT_MARGIN}," in c.qemu.plugin_args
    assert f"target_pc_last={K}" in c.qemu.plugin_args
    assert c._pc_hit_count == (K - PC_HIT_COUNT_MARGIN, K)


@pytest.mark.parametrize("features,firmware", [
    ({"pc_hit_trigger", "stop_witness"}, None),            # older plugin
    ({"pc_hit_trigger", "pc_hit_count"}, None),            # no witness to read
    ({"pc_hit_trigger", "stop_witness", "pc_hit_count"}, "fw.elf"),
])
def test_otherwise_the_plugin_fires_on_k_itself(features, firmware):
    c = _armer(features, firmware)
    BaseCampaign._arm_pc_hit_trigger(c, (PC, K))
    assert f"target_pc_hits={K}," in c.qemu.plugin_args
    assert "target_pc_last" not in c.qemu.plugin_args
    assert c._pc_hit_count is None


# -- the stop -----------------------------------------------------------------

def _witness(path, upto, fire=K - PC_HIT_COUNT_MARGIN, over=False):
    lines = [f"fired pc_hit {fire}", "released"]
    lines += [f"hit pc_hit {n}" for n in range(fire + 1, min(upto, K) + 1)]
    if over:
        lines.append(f"overshot pc_hit {K + 1}")
    path.write_text("\n".join(lines) + "\n")


@pytest.fixture
def stopper(tmp_path, monkeypatch):
    c = _campaign(tmp_path, monkeypatch, _Flip)
    c.gdb = Mock()
    c.gdb.set_breakpoint.return_value = 1
    c.gdb.continue_execution.return_value = "breakpoint-hit"
    c.qemu = Mock()
    c._restored_from_checkpoint = True          # no fim_init leg
    c._pc_trigger_path = str(tmp_path / "t")
    c._stop_witness_path = str(tmp_path / "w")
    c._pc_hit_count = (K - PC_HIT_COUNT_MARGIN, K)
    monkeypatch.setattr(c, "_run_to_plugin_trigger", Mock())
    return c


def test_a_pause_on_the_target_after_exactly_k_hits_is_the_stop(stopper, tmp_path):
    _witness(tmp_path / "w", K)
    stopper.gdb.get_pc.return_value = PC
    stopper._execute_to_injection_point_breakpoint(PC, hit_instance=K)
    stopper.gdb.set_breakpoint.assert_not_called()
    assert stopper._last_actual_pc == PC


@pytest.mark.parametrize("pc_at_pause,ignore", [(PC + 8, 15), (PC, 14)])
def test_gdb_counts_the_rest_from_the_recorded_count(stopper, tmp_path, pc_at_pause, ignore):
    # Hit K-15 at the pause; the thread gdb resumes is stepped over a
    # breakpoint at its own PC uncounted, so on the target one hit less.
    _witness(tmp_path / "w", K - 15)
    stopper.gdb.get_pc.side_effect = [pc_at_pause, PC]
    stopper.gdb.continue_execution.side_effect = lambda **kw: (
        _witness(tmp_path / "w", K), "breakpoint-hit")[1]
    stopper._execute_to_injection_point_breakpoint(PC, hit_instance=K)
    assert stopper.gdb.set_breakpoint.call_args.kwargs["ignore_count"] == ignore
    assert stopper._last_actual_pc == PC


@pytest.mark.parametrize("upto,over,pc", [
    (K - 1, False, PC),         # one hit short
    (K, True, PC),              # a hit past K started
    (K, False, PC + 4),         # not on the target
])
def test_a_stop_the_record_does_not_certify_is_refused(stopper, tmp_path, upto, over, pc):
    _witness(tmp_path / "w", K - 15)
    stopper.gdb.get_pc.side_effect = [PC + 8, pc]
    stopper.gdb.continue_execution.side_effect = lambda **kw: (
        _witness(tmp_path / "w", upto, over=over), "breakpoint-hit")[1]
    with pytest.raises(CampaignExecutionError, match="infrastructure failure: stop off target"):
        stopper._execute_to_injection_point_breakpoint(PC, hit_instance=K)
    stopper.gdb.delete_breakpoint.assert_called_with(1)


def test_without_the_count_a_pause_on_the_target_is_still_the_stop(stopper, tmp_path):
    stopper._pc_hit_count = None
    stopper.gdb.get_pc.return_value = PC
    stopper._execute_to_injection_point_breakpoint(PC, hit_instance=K)
    stopper.gdb.set_breakpoint.assert_not_called()


# -- retries -------------------------------------------------------------------

MISS = ("Program reached fim_exit without hitting breakpoint at 0x800000a0 "
        "(hit 12000 does not occur in this run)")


def _drive_counted(campaign, monkeypatch, outcomes, fired=True, tmp=None):
    """outcomes[i] is what attempt i's arrival does (None = arrives).
    fired: the plugin's witness records an early fire on each counted try.
    Returns the result and, per attempt, (pc_hit, rung)."""
    started = []
    witness = (tmp or campaign.output_dir) + "/w"

    def start(**kw):
        started.append((kw.get("pc_hit"), campaign._stop_rung))
        on = kw.get("pc_hit") is not None
        campaign._pc_trigger_path = "/tmp/t" if on else None
        campaign._pc_hit_count = ((K - PC_HIT_COUNT_MARGIN if campaign._stop_rung == "counted"
                                   else K, K) if on else None)
        campaign._stop_witness_path = witness if on else None
        with open(witness, "w") as fh:
            fh.write(f"fired pc_hit {K - PC_HIT_COUNT_MARGIN}\nreleased\n" if fired else "")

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
        FaultSpec(index=0, instruction_count=PC, target_type="register",
                  target_name="x31", bit_position=7, hit_instance=K))
    return result, started


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    c = _campaign(tmp_path, monkeypatch, _Flip)
    os.makedirs(c.output_dir, exist_ok=True)
    return c


def test_a_certified_counted_stop_says_so(campaign, monkeypatch):
    result, started = _drive_counted(campaign, monkeypatch, [None])
    assert started == [((PC, K), "counted")]
    assert result.stop_path == "pc_hit_counted"


@pytest.mark.parametrize("outcomes,rungs,path", [
    ([None], ["counted"], "pc_hit_counted"),
    ([REFUSED, None], ["counted", "at_k"], "pc_hit_at_k"),
    ([MISS, None], ["counted", "at_k"], "pc_hit_at_k"),           # exit before K
    ([REFUSED, REFUSED, None], ["counted", "at_k", "at_k"], "gdb_ignore_count"),
    ([REFUSED, MISS, None], ["counted", "at_k", "at_k"], "gdb_ignore_count"),  # miss on the next boot
    ([MISS, REFUSED, None], ["counted", "at_k", "at_k"], "gdb_ignore_count"),
])
def test_the_drawn_fault_is_the_injected_fault_on_every_path(
        campaign, monkeypatch, outcomes, rungs, path):
    result, started = _drive_counted(campaign, monkeypatch, outcomes)
    assert [r for _, r in started] == rungs
    # gdb's count runs without the plugin: no PC hit armed for it.
    assert [p for p, _ in started] == [(PC, K)] * (len(outcomes) - (path == "gdb_ignore_count")) + (
        [None] if path == "gdb_ignore_count" else [])
    assert result.error_message is None and result.stop_path == path
    assert (result.instruction_count, result.hit_instance, result.target_name,
            result.bit_position) == (PC, K, "x31", 7)


@pytest.mark.parametrize("outcomes", [
    [MISS, MISS, MISS],
    [REFUSED, REFUSED, MISS],
    [MISS, REFUSED, "Program exited (code=0) before reaching target hit 12000"],
])
def test_a_fault_that_cannot_be_reached_is_an_infrastructure_failure_not_a_redraw(
        campaign, monkeypatch, outcomes):
    with pytest.raises(CampaignExecutionError, match="^infrastructure failure"):
        _drive_counted(campaign, monkeypatch, outcomes)


def test_a_miss_before_any_early_fire_is_main_s_miss(campaign, monkeypatch):
    """The program ended before the plugin fired at all (no hold yet): the
    run is main's, and so is the miss, which draws another point."""
    campaign.window_hits = {PC + 8: 1}
    monkeypatch.setattr(campaign, "_select_injection_address", lambda: PC + 8)
    result, started = _drive_counted(campaign, monkeypatch, [MISS, None], fired=False)
    assert started[0] == ((PC, K), "counted")
    assert started[1][0] != (PC, K)


# -- live ----------------------------------------------------------------------

LOOP_HEAD = r"""
.option norvc
.text
.globl _start
_start:
    li s0, 0
    li s1, 400000
    call fim_init
.globl target
target:
    addi s0, s0, 1
    addi s1, s1, -1
    bnez s1, target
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
1:  j 1b
.globl fim_init
fim_init:
    ret
.globl fim_exit
fim_exit:
    ret
"""


class _Reader(BaseCampaign):
    """Reads s0 on every hart where the stop landed instead of flipping a bit."""
    harts = 1
    reached = None

    def inject_fault(self, target, fault_model, bit_position=None):
        s0 = []
        for hart in range(self.harts):
            if self.harts > 1:
                self.gdb.select_hart(hart)
            s0.append(self.gdb.read_register("s0"))
        if self.harts > 1:
            self.gdb.select_hart(0)
        type(self).reached = s0
        return (0, 0, bit_position or 0)

    def _select_injection_target(self):
        return ("register", "x31")


def _live_row(tmp_path, monkeypatch, source, harts, features):
    from fim.core.gdb_controller import GDBController
    from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
    from fim.utils.elf_parser import ELFParser
    src = tmp_path / "g.S"
    src.write_text(source)
    elf = tmp_path / "g.elf"
    subprocess.run([GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                    "-o", str(elf), str(src)], check=True)
    parser = ELFParser(str(elf))
    pc = parser.get_symbol_address("target")
    monkeypatch.setattr(BaseCampaign, "_bind_golden", lambda self: None)
    monkeypatch.setattr(_Reader, "harts", harts)
    c = _campaign(tmp_path, monkeypatch, _Reader,
                  extra=f"num_cores: {harts}\ntarget_core: 0\n" if harts > 1 else "")
    gdb_port, qmp_port = alloc_free_port_pair()
    c.qemu = QEMUController(elf_path=str(elf), qemu_binary=QEMU, cpu="rv64", memory="64M",
                            gdb_port=gdb_port, qmp_port=qmp_port, num_cores=harts)
    c.gdb = GDBController(GDB, port=gdb_port, timeout=5, mi_async=True)
    c.elf_parser = parser
    c.elf_path = str(elf)
    c._pc_trigger_plugin = PLUGIN
    c._qemu_sim_package = False
    c._plugin_features = set(features)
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
    assert result.actual_pc == pc
    from fim.analysis.classifier import OutcomeClassifier
    assert OutcomeClassifier(golden_output="OK\n").classify(
        result.timed_out, bool(result.crashed), result.uart_output,
        exit_code=result.exit_code).value == "masked", (result.uart_output, result.exit_code)
    return result


live = pytest.mark.skipif(
    not (os.path.exists(QEMU) and GCC and GDB and os.path.exists(PLUGIN)),
    reason="needs QEMU, gdb-multiarch, riscv64-unknown-elf-gcc and "
           "HFIM_TEST_ICOUNT_PLUGIN (a plugin with stop_witness and pc_hit_count)")


@pytest.mark.live_simulator
@live
@pytest.mark.parametrize("features,path", [
    ({"pc_hit_trigger", "stop_witness"}, ""),
    ({"pc_hit_trigger", "stop_witness", "pc_hit_count"}, "pc_hit_counted"),
])
def test_a_loop_head_target_stops_on_the_drawn_hit_not_one_late(
        tmp_path, monkeypatch, features, path):
    result = _live_row(tmp_path, monkeypatch, LOOP_HEAD, 1, features)
    assert _Reader.reached == [K]          # 12001 before the fix
    assert result.stop_path == path


@pytest.mark.live_simulator
@live
def test_two_harts_on_one_loop_stop_on_the_drawn_hit_counted(tmp_path, monkeypatch):
    result = _live_row(tmp_path, monkeypatch, TWO_HARTS, 2,
                       {"pc_hit_trigger", "stop_witness", "pc_hit_count"})
    assert sum(_Reader.reached) == K, _Reader.reached
    assert result.stop_path == "pc_hit_counted"
