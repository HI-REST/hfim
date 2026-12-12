# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A rejected resume is an infrastructure failure, and a hang cutoff has a
second witness besides its marker file.

GDB answering -exec-continue with ^error used to be ignored: the run then
waited for a stop that could not come and was recorded as a guest TIMEOUT.
The icount hang cutoff was known only from its marker file; if the plugin
could not write it, the cutoff's _exit(0) read as a clean exit.
"""

from unittest.mock import MagicMock, patch

import pytest

from fim.campaigns.base_campaign import CampaignExecutionError
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController


REJECTED = [{"type": "result", "message": "error", "token": None,
             "payload": {"msg": "Cannot execute this command while the target is running."}}]


def _connected_gdb(responses):
    c = GDBController(gdb_binary="/usr/bin/gdb", timeout=2)
    c._gdbmi = MagicMock()
    # GDB echoes the command's token on its result records.
    c._gdbmi.write.side_effect = lambda cmd, *a, **k: [
        dict(r, token=int(cmd.split("-", 1)[0]))
        if r.get("type") == "result" and cmd.split("-", 1)[0].isdigit() else r
        for r in responses]
    c._gdbmi.get_gdb_response.return_value = []
    c._connected = True
    return c


def test_a_rejected_resume_raises_at_once():
    gdb = _connected_gdb(REJECTED)
    with pytest.raises(GDBError) as exc:
        gdb.continue_execution(timeout=2)
    assert "infrastructure failure" in str(exc.value)
    assert "Timeout" not in str(exc.value)


def test_an_accepted_resume_still_waits_for_the_stop():
    gdb = _connected_gdb([{"type": "result", "message": "running", "payload": None}])
    gdb._gdbmi.get_gdb_response.return_value = [
        {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}]
    assert gdb.continue_execution(timeout=2) == "breakpoint-hit"


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    from fim.campaigns.base_campaign import BaseCampaign

    class C(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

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


def test_a_rejected_resume_is_an_infrastructure_failure_not_a_timeout(campaign):
    campaign.gdb = _connected_gdb(REJECTED)
    campaign.qemu.get_exit_status.return_value = (False, None)
    campaign.qemu.get_uart_output.return_value = ""
    with pytest.raises(CampaignExecutionError) as exc:
        campaign._execute_with_timeout()
    assert "infrastructure failure" in str(exc.value)


def _qemu_with_stderr(tmp_path, lines):
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    q = QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       docker_image="img")
    q._stderr_lines = list(lines)
    return q


def test_a_cutoff_whose_marker_is_missing_is_still_a_cutoff(campaign, tmp_path):
    campaign._hang_trigger_path = str(tmp_path / "never-written.hang")
    campaign.qemu = _qemu_with_stderr(tmp_path, [
        "[icount] Hang cutoff: 300 (hang_trigger=x)\n",
        "[icount] HANG cutoff at instruction 300 (limit 300), terminating\n"])
    assert campaign._consume_hang_trigger() is True


def test_no_cutoff_without_either_witness(campaign, tmp_path):
    campaign._hang_trigger_path = str(tmp_path / "never-written.hang")
    campaign.qemu = _qemu_with_stderr(tmp_path, [
        "[icount] Hang cutoff: 300 (hang_trigger=x)\n"])
    assert campaign._consume_hang_trigger() is False


def _cmd(tmp_path, extra_args):
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    q = QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       docker_image="img", plugin_path="/opt/qemu/lib/libicount_breakpoint.so",
                       extra_args=extra_args, working_dir=str(tmp_path))
    return q, q._build_qemu_command()


def test_plugin_messages_reach_stderr(tmp_path):
    """QEMU prints qemu_plugin_outs only under -d plugin; without it the
    cutoff line never reaches stderr."""
    _, cmd = _cmd(tmp_path, [])
    i = cmd.index("-d")
    assert cmd[i + 1] == "plugin"


def test_a_campaign_mask_keeps_the_plugin_messages(tmp_path):
    """QEMU keeps only the last -d. A campaign's own mask is extended with
    plugin instead of replacing it (QEMU 9.2.4: -d guest_errors alone hid a
    real cutoff whose marker was missing, which read as masked)."""
    _, cmd = _cmd(tmp_path, ["-d", "guest_errors"])
    masks = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-d"]
    assert masks == ["guest_errors,plugin"]
    _, cmd = _cmd(tmp_path, ["-d", "in_asm,plugin"])
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-d"] == ["in_asm,plugin"]


def test_a_d_file_is_not_read_as_cutoff_evidence(campaign, tmp_path):
    """-D names a file other workers can share (and QEMU may expand a %d
    in it): a cutoff line there is not this launch's evidence. The plugin
    records the cutoff in this launch's witness instead."""
    q, _ = _cmd(tmp_path, ["-D", "qemu.log"])
    (tmp_path / "qemu.log").write_text(
        "[icount] HANG cutoff at instruction 900 (limit 900), terminating\n")
    assert q.hang_cutoff_reported() is False
    campaign._hang_trigger_path = str(tmp_path / "never-written.hang")
    campaign._stop_witness_path = None
    campaign.qemu = q
    assert campaign._consume_hang_trigger() is False
