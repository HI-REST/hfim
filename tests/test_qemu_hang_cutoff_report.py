# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A QEMU run ended by the icount hang cutoff is a TIMEOUT, not a rejected
resume.

The plugin _exit(0)s QEMU at factor x golden_icount and gdb reports the
thread gone. Under the docker runtime the process hfim watches is the
`docker run` client, which exits only once the container is removed: read
right then, it was "still running", the run took the end for a stop at the
state capture breakpoint, resumed a machine that was gone and recorded
gdb's "The program is not being run" as an infrastructure failure, before
the cutoff's marker was ever read. A real rejection, with no cutoff behind
it, stays an infrastructure failure.
"""

import os
import shutil
import subprocess
import time
from unittest.mock import Mock, patch

import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, FaultSpec
from fim.core.configuration.frozen import with_changes
from fim.core.gdb_controller import GDBError

REJECTED = ("infrastructure failure: GDB rejected the resume (-exec-continue): "
            "The program is not being run.")


class _Flip(BaseCampaign):
    def inject_fault(self, target, fault_model, bit_position=None):
        return (0, 1, bit_position or 0)

    def _select_injection_target(self):
        return ("register", "x10")


def _campaign(tmp_path, monkeypatch, cls=_Flip):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 1
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 10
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
        c = cls(str(cfg))
        c.setup()
    # Set up without a golden, then run as an icount campaign.
    c.config = with_changes(c.config, injection_mode="icount")
    return c


def _drive(campaign, monkeypatch, tmp_path, stops, process_exits_after, cutoff, code=0):
    """Run one icount faultlist row past the injection. stops[i] is what
    the i-th resume does (a stop reason, or a GDBError message it raises).
    The watched process reads as exited process_exits_after seconds after
    the first resume (None: never), with `code`. cutoff: the plugin wrote
    its marker."""
    marker = tmp_path / "fim_2.hang"
    resumed = []

    def start(**kw):
        campaign._hang_trigger_path = str(marker)
        if cutoff:
            marker.write_text("1000\n")

    def resume(*a, **k):
        resumed.append(time.monotonic())
        stop = stops[len(resumed) - 1]
        if stop.startswith("infrastructure failure"):
            raise GDBError(stop)
        return stop

    def exit_status():
        ended = (process_exits_after is not None and resumed
                 and time.monotonic() - resumed[0] >= process_exits_after)
        return (True, code) if ended else (False, None)

    monkeypatch.setattr(campaign, "_start_qemu_for_injection", start)
    for step in ("_connect_gdb_for_injection", "_restore_checkpoint",
                 "_launch_serial_feeder", "_stop_serial_feeder",
                 "_execute_to_injection_point"):
        monkeypatch.setattr(campaign, step, Mock())
    monkeypatch.setattr(campaign, "_exit_code_at_fim_exit", lambda: None)
    campaign.gdb.continue_execution.side_effect = resume
    campaign.gdb.is_connected.return_value = True
    campaign.qemu.get_exit_status.side_effect = exit_status
    campaign.qemu.get_uart_output.return_value = ""
    campaign.qemu.qemu_error_line.return_value = None
    campaign.qemu.hang_cutoff_reported.return_value = False
    return campaign._run_single_injection_from_spec(
        FaultSpec(index=0, instruction_count=300, target_type="register",
                  target_name="x10", bit_position=3))


def test_a_cutoff_seen_before_the_docker_client_exits_is_a_timeout(tmp_path, monkeypatch):
    # gdb sees the stub go at once; the client exits 0.5 s later.
    c = _campaign(tmp_path, monkeypatch)
    result = _drive(c, monkeypatch, tmp_path, ["exited", REJECTED], 0.5, cutoff=True)
    assert result.error_message is None
    assert result.timed_out is True and result.hang_cutoff is True
    assert result.exit_code == 0
    # The machine was gone: nothing was resumed after the end.
    assert c.gdb.continue_execution.call_count == 1


def test_a_cutoff_whose_resume_is_refused_is_still_a_timeout(tmp_path, monkeypatch):
    # The watched process outlives every wait: the cutoff's marker decides.
    c = _campaign(tmp_path, monkeypatch)
    monkeypatch.setattr(BaseCampaign, "PROGRAM_END_EXIT_WAIT_S", 0.2)
    result = _drive(c, monkeypatch, tmp_path, ["exited", REJECTED], None, cutoff=True)
    assert result.error_message is None
    assert result.timed_out is True and result.hang_cutoff is True


def test_a_rejected_resume_without_a_cutoff_is_an_infrastructure_failure(tmp_path, monkeypatch):
    # Stopped at the capture breakpoint, the machine alive, the cutoff armed
    # but never reached: gdb refusing the resume is the infrastructure.
    c = _campaign(tmp_path, monkeypatch)
    c.config = with_changes(c.config, state_capture_function="capture_here",
                            observable_outputs={"variables": [{"name": "value"}]})
    refused = ("infrastructure failure: GDB rejected the resume (-exec-continue): "
               "Cannot insert breakpoint 2.")
    with pytest.raises(CampaignExecutionError,
                       match=r"GDB rejected the resume \(-exec-continue\): Cannot insert"):
        _drive(c, monkeypatch, tmp_path, ["breakpoint-hit", refused], None, cutoff=False)


# ---- a QEMU killed under the docker runtime ---------------------------------------
#
# The `docker run` client reports a QEMU killed by signal N as 128+N (docker
# kill: 137), a number a guest can also exit with (fim_exit(137)). QEMU says
# on QMP when the guest asked it to stop; a killed QEMU never does.

def _row(code, hang_cutoff=False):
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(injection_id=1, instruction_count=300, target_type="register",
                        target_name="x10", original_value=0, faulty_value=1, bit_position=3)
    r.exit_code = code
    r.hang_cutoff = hang_cutoff
    r.timed_out = hang_cutoff
    return r


def _docker_qemu(asked):
    q = Mock()
    q.docker_image = "hfim-sim-qemu:9.2.4"
    q.guest_shutdown_reported.return_value = asked
    return q


def test_a_docker_qemu_killed_by_a_signal_is_an_infrastructure_failure(tmp_path, monkeypatch):
    c = _campaign(tmp_path, monkeypatch)
    c.qemu = _docker_qemu(False)
    r = _row(137)
    c._flag_qemu_self_exit(r)
    assert r.error_message == ("infrastructure failure: QEMU was killed by signal 9 "
                               "(docker run exited 137, and QEMU reported no guest shutdown)")


def test_a_guest_that_exits_137_under_docker_is_its_own_code(tmp_path, monkeypatch):
    c = _campaign(tmp_path, monkeypatch)
    for asked in (True, None):   # QEMU reported the guest's stop, or nothing can be read
        c.qemu = _docker_qemu(asked)
        r = _row(137)
        c._flag_qemu_self_exit(r)
        assert r.error_message is None and r.exit_code == 137


def test_the_cutoff_and_the_native_runtime_are_not_read_as_docker_signals(tmp_path, monkeypatch):
    c = _campaign(tmp_path, monkeypatch)
    c.qemu = _docker_qemu(False)
    r = _row(137, hang_cutoff=True)
    c._flag_qemu_self_exit(r)
    assert r.error_message is None and r.timed_out is True
    c.qemu = _docker_qemu(False)
    c.qemu.docker_image = None   # natively a signal is -N, and 137 is the guest's
    r = _row(137)
    c._flag_qemu_self_exit(r)
    assert r.error_message is None
    r = _row(-9)
    c._flag_qemu_self_exit(r)
    assert r.error_message == "infrastructure failure: QEMU was killed by signal 9"


def test_a_docker_kill_during_a_row_is_an_infrastructure_failure(tmp_path, monkeypatch):
    # gdb sees the stub go, the client exits 137, QMP has no guest shutdown.
    c = _campaign(tmp_path, monkeypatch)
    c.qemu.docker_image = "hfim-sim-qemu:9.2.4"
    c.qemu.guest_shutdown_reported.return_value = False
    result = _drive(c, monkeypatch, tmp_path, ["exited"], 0.2, cutoff=False, code=137)
    assert result.exit_code == 137
    assert result.error_message == ("infrastructure failure: QEMU was killed by signal 9 "
                                    "(docker run exited 137, and QEMU reported no guest shutdown)")


def test_qmp_tells_a_guest_shutdown_from_a_closed_socket(tmp_path):
    import socket
    from fim.core.qemu_controller import QEMUController
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    for sent, expected in (
            (b'{"event": "SHUTDOWN", "data": {"guest": true, "reason": "guest-panic"}}\r\n', True),
            (b'{"event": "SHUTDOWN", "data": {"guest": false, "reason": "host-signal"}}\r\n', False),
            (b"", False)):
        q = QEMUController(elf_path=str(elf), qemu_binary=IMAGE_QEMU, docker_image="img")
        here, there = socket.socketpair()
        q._qmp_socket = here
        there.sendall(sent)
        there.close()
        try:
            assert q.guest_shutdown_reported(wait=2) is expected
        finally:
            here.close()
    q._qmp_socket = None
    q._guest_shutdown = False
    assert q.guest_shutdown_reported() is None


# ---- real QEMU in its docker image -----------------------------------------------

# The image a docker-runtime campaign runs (hfim-sim-qemu's manifest), with
# the binary and the plugin at the paths it gives them inside the image.
IMAGE = os.environ.get("HFIM_TEST_QEMU_IMAGE", "hfim-sim-qemu:9.2.4")
IMAGE_QEMU = "/opt/qemu/bin/qemu-system-riscv64"
IMAGE_PLUGIN = "/opt/qemu/lib/libicount_breakpoint.so"
GCC = shutil.which("riscv64-unknown-elf-gcc")
GDB = shutil.which("gdb-multiarch")


def _have_image():
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "image", "inspect", IMAGE],
                          capture_output=True).returncode == 0


# fim_init, then a loop that never ends: the post-injection run can only
# end at the hang cutoff.
HANG = """\
.option norvc
.text
.globl _start
_start:
    call fim_init
    li s0, 0
loop:
    addi s0, s0, 1
    j loop
.globl fim_init
fim_init:
    ret
.globl fim_exit
fim_exit:
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
1:  j 1b
"""


@pytest.mark.live_simulator
@pytest.mark.skipif(not (GCC and GDB and _have_image()),
                    reason="needs docker with the hfim-sim-qemu image (HFIM_TEST_QEMU_IMAGE), "
                           "gdb-multiarch and riscv64-unknown-elf-gcc")
def test_a_hang_cutoff_under_the_docker_runtime_is_a_timeout(tmp_path, monkeypatch):
    """Measured at 1.21.0: this row was "GDB rejected the resume
    (-exec-continue): The program is not being run." on every hang."""
    from fim.core.gdb_controller import GDBController
    from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
    from fim.utils.elf_parser import ELFParser
    src = tmp_path / "hang.S"
    src.write_text(HANG)
    elf = tmp_path / "hang.elf"
    subprocess.run([GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                    "-o", str(elf), str(src)], check=True)

    monkeypatch.setattr(BaseCampaign, "_bind_golden", lambda self: None)
    monkeypatch.setattr(BaseCampaign, "_launch_serial_feeder", lambda self: None)
    c = _campaign(tmp_path, monkeypatch)
    gdb_port, qmp_port = alloc_free_port_pair()
    c.qemu = QEMUController(elf_path=str(elf), qemu_binary=IMAGE_QEMU, docker_image=IMAGE,
                            cpu="rv64", memory="64M", gdb_port=gdb_port, qmp_port=qmp_port,
                            plugin_path=IMAGE_PLUGIN)
    c.gdb = GDBController(GDB, port=gdb_port, timeout=5, mi_async=True)
    c.elf_parser = ELFParser(str(elf))
    c.elf_path = str(elf)
    c._qemu_sim_package = False
    c._gdb_elf_arg = lambda: str(elf)
    c.golden_output = ""
    c.golden_execution_time = 1.0
    c.fim_init_icount = 0
    # Far enough past the injection that the cutoff lands while gdb waits
    # for the stop, not inside its answer to the resume (as in a campaign).
    c._hang_icount = 2000000
    try:
        result = c._run_single_injection_from_spec(
            FaultSpec(index=0, instruction_count=500, target_type="register",
                      target_name="x10", bit_position=3))
    finally:
        c.qemu.stop()
    assert result.error_message is None, result.error_message
    assert result.timed_out is True and result.hang_cutoff is True
    assert result.exit_code == 0


GUEST_137 = """\
.option norvc
.text
.globl _start
_start:
    li t0, 0x100000
    li t1, (137 << 16) | 0x3333
    sw t1, 0(t0)
1:  j 1b
"""


@pytest.mark.live_simulator
@pytest.mark.skipif(not (GCC and _have_image()),
                    reason="needs docker with the hfim-sim-qemu image (HFIM_TEST_QEMU_IMAGE) "
                           "and riscv64-unknown-elf-gcc")
def test_docker_reports_a_kill_and_a_guest_exit_137_alike_and_qmp_tells_them_apart(tmp_path):
    from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
    elfs = {}
    for name, text in (("guest", GUEST_137), ("loop", HANG)):
        (tmp_path / f"{name}.S").write_text(text)
        elfs[name] = tmp_path / f"{name}.elf"
        subprocess.run([GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                        "-o", str(elfs[name]), str(tmp_path / f"{name}.S")], check=True)
    seen = {}
    for name in ("guest", "loop"):
        gdb_port, qmp_port = alloc_free_port_pair()
        q = QEMUController(elf_path=str(elfs[name]), qemu_binary=IMAGE_QEMU,
                           docker_image=IMAGE, cpu="rv64", memory="64M",
                           gdb_port=gdb_port, qmp_port=qmp_port)
        try:
            q.start()
            q.resume_vm()
            if name == "loop":
                time.sleep(1)
                subprocess.run(["docker", "kill", q._container_name], capture_output=True)
            seen[name] = (q._process.wait(timeout=60), q.guest_shutdown_reported())
        finally:
            q.stop()
    assert seen == {"guest": (137, True), "loop": (137, False)}
