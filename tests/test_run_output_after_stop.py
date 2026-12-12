# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An injection reads its console output after QEMU has stopped, and its
start has no fixed waits.

The final output used to be a snapshot taken while QEMU was still alive,
after a fixed 0.5 s wait for the reader thread; whatever the reader had not
yet read was lost from output.txt and from classification. Now the run
stops QEMU first (its readers then reach EOF) and reads the output after.
"""

import time
from unittest.mock import Mock, patch

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core.configuration.frozen import with_changes


@pytest.fixture
def temp_config_file(tmp_path):
    p = tmp_path / "test_config.yaml"
    p.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 10
target_types: ["register"]
target_registers: ["x10", "x11"]
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
checkpoint_locations: ["main"]
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/riscv64-unknown-linux-gnu-gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
continue_on_error: true
""")
    return str(p)


@pytest.fixture
def temp_elf_file(tmp_path):
    d = tmp_path / "build" / "test_benchmark" / "bin"
    d.mkdir(parents=True, exist_ok=True)
    elf = d / "test_benchmark.elf"
    elf.write_bytes(b"\x7fELF")
    return str(elf)


@pytest.fixture
def campaign_class():
    from fim.campaigns.base_campaign import BaseCampaign

    class OutputCampaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0x1234, 0x1235, bit_position or 0)

        def _select_injection_target(self):
            return ("register", "x10")

    return OutputCampaign


class _QEMUWithUnreadOutput:
    """QEMU whose last console line reaches the buffer only once the
    process is stopped and its reader drained, as a line still in the pipe
    does."""

    def __init__(self):
        self.buffer = "uartdmr start\n"
        self.stopped = False

    def get_uart_output(self, wait_time=0.5):
        return self.buffer

    def stop(self):
        if not self.stopped:
            self.stopped = True
            self.buffer += "DMR MISMATCH\n"

    def get_exit_status(self):
        return (True, 1)

    def qemu_error_line(self):
        return None


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_output_is_read_after_qemu_stops(mock_ckpt, mock_gdb, mock_qemu,
                                         temp_config_file, temp_elf_file,
                                         campaign_class, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    campaign = campaign_class(temp_config_file)
    campaign.setup()
    qemu = _QEMUWithUnreadOutput()
    campaign.qemu = qemu
    campaign.gdb.continue_execution.return_value = "qemu-exited"
    for step in ("_start_qemu_for_injection", "_connect_gdb_for_injection",
                 "_restore_checkpoint", "_execute_to_injection_point",
                 "_launch_serial_feeder", "_stop_serial_feeder"):
        monkeypatch.setattr(campaign, step, Mock())

    result = campaign._run_single_injection_from_spec(
        FaultSpec(index=0, instruction_count=100, target_type="register",
                  target_name="x10", bit_position=3))

    assert qemu.stopped
    assert result.exit_code == 1
    assert result.uart_output == "uartdmr start\nDMR MISMATCH\n"
    written = list(tmp_path.rglob("output.txt"))
    assert written and written[0].read_text() == "uartdmr start\nDMR MISMATCH\n"


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_start_has_no_fixed_wait_after_qemu_is_ready(mock_ckpt, mock_gdb, mock_qemu,
                                                     temp_config_file, temp_elf_file,
                                                     campaign_class, tmp_path, monkeypatch):
    """QEMUController.start() returns once its QMP answers with this
    launch's name; the campaign adds no settling sleep after it."""
    monkeypatch.chdir(tmp_path)
    campaign = campaign_class(temp_config_file)
    campaign.setup()
    campaign._prepare_serial_feeder = Mock()
    campaign.config = with_changes(campaign.config, injection_mode="timer")
    campaign.qemu.get_exit_status.return_value = (False, None)
    t0 = time.monotonic()
    campaign._start_qemu_for_injection(injection_id=1)
    assert time.monotonic() - t0 < 0.3
    campaign.qemu.start.assert_called_once()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_a_qemu_dead_right_after_start_is_still_a_start_failure(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        campaign_class, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    campaign = campaign_class(temp_config_file)
    campaign.setup()
    campaign._prepare_serial_feeder = Mock()
    campaign.config = with_changes(campaign.config, injection_mode="timer")
    campaign.qemu.get_exit_status.return_value = (True, 1)
    from fim.campaigns.base_campaign import CampaignExecutionError
    with pytest.raises(CampaignExecutionError, match="infrastructure failure"):
        campaign._start_qemu_for_injection(injection_id=1)
    assert campaign.qemu.start.call_count == 3
