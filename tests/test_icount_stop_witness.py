# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A trigger stop that did not land on the drawn instruction is refused.

The icount plugin holds the vCPU for at most 2 s while the campaign pauses
the machine, and the pause lands where the vCPU next checks for it. Asked
with witness=<path> (feature stop_witness), the plugin records "fired",
then "released" or "expired", and "overshot <n>" when a later instruction
started before the pause took effect. The campaign used to accept any stop;
it now accepts one only on fired + released, refuses the rest (a missing
witness included), records refused stops and runs the same fault again on
a fresh boot. A plugin without the feature is not asked and its stops are
taken as before.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from fim.campaigns.base_campaign import CampaignExecutionError, FaultSpec


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    from fim.campaigns.base_campaign import BaseCampaign

    class C(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, bit_position or 0)

        def _select_injection_target(self):
            return ("register", "x10")

    cfg = tmp_path / "c.yaml"
    cfg.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 1
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 2
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/gdb"
output_dir: "results"
""")
    elf = tmp_path / "build" / "test_benchmark" / "bin"
    elf.mkdir(parents=True)
    (elf / "test_benchmark.elf").write_bytes(b"\x7fELF")
    monkeypatch.chdir(tmp_path)
    with patch('fim.campaigns.base_campaign.QEMUController'), \
            patch('fim.campaigns.base_campaign.GDBController'), \
            patch('fim.campaigns.base_campaign.CheckpointManager'):
        c = C(str(cfg))
        c.setup()
    return c


class _PluginQEMU:
    """Pauses like QEMU, leaving the witness records the plugin would."""

    def __init__(self, witness, records, precise=True, log=""):
        self.witness, self.records = witness, records
        self.precise, self.log = precise, log

    def pause_vm(self, release=None, settle_s=0.1):
        if self.records is not None:
            with open(self.witness, "w") as fh:
                fh.write("".join(r + "\n" for r in self.records))
        if release:
            release()

    def get_exit_status(self):
        return (False, None)

    def _icount_targeted(self):
        return self.precise

    def plugin_log_text(self):
        return self.log


def _stop(campaign, tmp_path, records, precise=True, log="", features=("stop_witness",)):
    campaign._plugin_features = set(features)
    trigger = str(tmp_path / "fim_x.trigger")
    arg = campaign._stop_witness_arg(trigger)
    with open(trigger, "w") as fh:
        fh.write("instruction 100\n")
    campaign.qemu = _PluginQEMU(trigger + ".witness", records, precise, log)
    campaign.gdb = MagicMock()
    campaign.gdb.interrupt_execution.return_value = "signal-received"
    campaign._run_to_plugin_trigger(trigger, 2, "instruction 100")
    return arg


GOOD = ["fired instruction 100", "released"]


def test_a_stop_on_the_fired_instruction_is_accepted(campaign, tmp_path):
    assert _stop(campaign, tmp_path, GOOD) == f",witness={tmp_path}/fim_x.trigger.witness"


def test_an_expired_hold_is_refused(campaign, tmp_path):
    with pytest.raises(CampaignExecutionError, match="stop off target"):
        _stop(campaign, tmp_path, ["fired instruction 100", "expired"])


def test_an_overshoot_with_precise_stops_is_refused(campaign, tmp_path):
    with pytest.raises(CampaignExecutionError) as exc:
        _stop(campaign, tmp_path, GOOD + ["overshot 101"])
    assert "stop off target" in str(exc.value)
    assert "infrastructure failure" in str(exc.value)
    assert "101" in str(exc.value)


def test_an_overshoot_without_precise_stops_is_the_documented_trade(campaign, tmp_path):
    _stop(campaign, tmp_path, GOOD + ["overshot 107"], precise=False)


def test_a_repeat_pc_hit_is_refused_without_precise_stops(campaign, tmp_path):
    """A QMP stop that came late: the PC-hit witness said fired + released
    while the vCPU ran on through millions of instructions. The plugin
    records the fired vCPU's next hit of the PC; that is never a block-end
    trade, so it is refused whatever the precision setting."""
    for precise in (True, False):
        with pytest.raises(CampaignExecutionError) as exc:
            _stop(campaign, tmp_path, ["fired pc_hit 12000", "released",
                                       "overshot pc_hit 12001"], precise=precise)
        assert "infrastructure failure: stop off target" in str(exc.value)
        assert "12001" in str(exc.value)


def test_a_missing_witness_is_not_a_good_stop(campaign, tmp_path):
    # The plugin could not record (the judge's unwritable directory): no
    # witness at all must not read as a stop on the fired instruction.
    with pytest.raises(CampaignExecutionError, match="infrastructure failure.*unverified"):
        _stop(campaign, tmp_path, None)


def test_a_stop_without_a_release_record_is_not_a_good_stop(campaign, tmp_path):
    with pytest.raises(CampaignExecutionError, match="infrastructure failure.*unverified"):
        _stop(campaign, tmp_path, ["fired instruction 100"])


def test_a_witness_the_plugin_could_not_write_is_not_a_good_stop(campaign, tmp_path):
    with pytest.raises(CampaignExecutionError, match="infrastructure failure.*unverified"):
        _stop(campaign, tmp_path, GOOD,
              log="[icount] WITNESS write failed: overshot 101\n")


def test_a_plugin_without_the_feature_is_not_asked_and_not_checked(campaign, tmp_path):
    assert _stop(campaign, tmp_path, None, features=()) == ""


def test_a_refused_stop_runs_the_same_fault_again(campaign, tmp_path, monkeypatch):
    attempts = []

    def to_point(instruction_count, hit_instance):
        attempts.append(instruction_count)
        if len(attempts) == 1:
            raise CampaignExecutionError(
                "infrastructure failure: stop off target at instruction 100: "
                "instruction 101 started before the pause took effect")

    for step in ("_start_qemu_for_injection", "_connect_gdb_for_injection",
                 "_restore_checkpoint", "_launch_serial_feeder", "_stop_serial_feeder"):
        monkeypatch.setattr(campaign, step, Mock())
    monkeypatch.setattr(campaign, "_execute_to_injection_point", to_point)
    campaign.gdb.continue_execution.return_value = "qemu-exited"
    campaign.qemu.get_exit_status.return_value = (True, 0)
    campaign.qemu.get_uart_output.return_value = "done\n"
    campaign.qemu.qemu_error_line.return_value = None
    campaign.qemu.hang_cutoff_reported.return_value = False

    result = campaign._run_single_injection_from_spec(
        FaultSpec(index=0, instruction_count=100, target_type="register",
                  target_name="x10", bit_position=3))

    assert attempts == [100, 100]
    assert result.error_message is None
    assert result.instruction_count == 100
    notes = list(tmp_path.rglob("infra_diagnostics/injection_0001.txt"))
    assert notes and "stop off target" in notes[0].read_text()
