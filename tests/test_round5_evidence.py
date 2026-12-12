# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every check HFIM makes on qemu_args reads them the way QEMU does.

QEMU takes an option with one or two leading dashes ("-D" and "--D"), never
as "-D=value", and the value of an option with an argument is the next
argument, even when it starts with a dash. A check that knew only "-D"
forced `-d plugin` into a campaign that wrote its log with "--D
/dev/stdout": the plugin's lines went into the UART and a masked row
became an SDC. fim/core/qemu_options is the one reader; these tests hold
every check that uses it to both spellings.

In firmware-boot mode the stop wait also polls -thread-info. That read
takes whatever GDB sent before its answer, including a late ^error for the
resume; stopped threads after it are a target that never ran, so the
rejection is an infrastructure failure, not a breakpoint hit.
"""

import os
import shutil
import subprocess
from pathlib import Path

from unittest.mock import MagicMock

import pytest

from fim.core import qemu_options
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController

SPELLINGS = ("-D", "--D")


# ---- the reader -------------------------------------------------------------

def test_both_spellings_are_the_same_option():
    for spelling in ("-D", "--D"):
        option = qemu_options.last(["-d", "int", spelling, "/dev/stdout"], "D")
        assert option is not None and option.value == "/dev/stdout"


def test_what_qemu_refuses_is_not_the_option():
    # QEMU: "-D=/x: invalid option", "---D: invalid option"
    assert not qemu_options.given(["-D=/dev/stdout"], "D")
    assert not qemu_options.given(["---D", "/dev/stdout"], "D")


def test_a_value_that_starts_with_a_dash_is_not_an_option():
    args = ["-append", "-D /dev/stdout", "-d", "int"]
    assert not qemu_options.given(args, "D")
    assert qemu_options.last(args, "d").value == "int"


def test_a_disk_image_is_not_an_option_and_the_last_occurrence_counts():
    args = ["disk.img", "-d", "int", "--d", "guest_errors"]
    assert qemu_options.last(args, "d").value == "guest_errors"


# ---- the plugin log mask -----------------------------------------------------

def _qemu(tmp_path, extra_args, plugin_args=None):
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    binary = tmp_path / "qemu-system-riscv64"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    return QEMUController(elf_path=str(elf), qemu_binary=str(binary),
                          plugin_path="/opt/qemu/lib/libicount_breakpoint.so",
                          plugin_args=plugin_args, extra_args=list(extra_args),
                          working_dir=str(tmp_path))


def _masks(cmd):
    return [o.value for o in qemu_options.parse(cmd) if o.name == "d"]


GOLDEN = "output=/tmp/gold.json"
INJECTION = "target_icount=300,trigger=/tmp/t,hang_icount=900,hang_trigger=/tmp/h"


@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("plugin_args", (GOLDEN, INJECTION), ids=("golden", "injection"))
def test_a_log_file_in_either_spelling_gets_no_plugin_mask(tmp_path, spelling, plugin_args):
    """The golden and every injection keep the campaign's mask and log
    destination exactly as given."""
    user = ["-d", "guest_errors", spelling, "/dev/stdout"]
    cmd = _qemu(tmp_path, user, plugin_args)._build_qemu_command()
    assert cmd[-len(user):] == user
    assert _masks(cmd) == ["guest_errors"], cmd


def test_a_double_dash_mask_is_extended_in_place(tmp_path):
    cmd = _qemu(tmp_path, ["--d", "int"], INJECTION)._build_qemu_command()
    assert cmd[-2:] == ["--d", "int,plugin"]
    assert _masks(cmd) == ["int,plugin"]


def test_only_the_mask_qemu_uses_is_extended(tmp_path):
    cmd = _qemu(tmp_path, ["-d", "int", "--d", "guest_errors"], INJECTION)._build_qemu_command()
    assert cmd[-4:] == ["-d", "int", "--d", "guest_errors,plugin"]


# ---- the old-image cutoff check ----------------------------------------------

@pytest.fixture
def no_launch(monkeypatch):
    def refuse(*a, **k):
        raise OSError("not launched in this test")
    monkeypatch.setattr("fim.core.qemu_controller.subprocess.Popen", refuse)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_the_cutoff_check_sees_a_double_dash_log_file(tmp_path, no_launch, spelling):
    q = _qemu(tmp_path, [spelling, "/tmp/private-qemu.log"],
              f"hang_icount=100,hang_trigger={tmp_path}/absent/hang")
    with pytest.raises(RuntimeError, match="infrastructure failure: hang cutoff unverifiable"):
        q.start()


# ---- the board clock -----------------------------------------------------------

@pytest.mark.parametrize("spelling", ("-icount", "--icount"))
def test_a_campaign_icount_in_either_spelling_replaces_the_board_clock(monkeypatch, spelling):
    from fim.core import qemu_launch
    from fim.utils import board
    monkeypatch.setattr(board, "icount_args", lambda config: ["-icount", "shift=0"])
    own = [spelling, "shift=3"]
    assert list(qemu_launch._extra_args({"qemu_args": own})) == own


# ---- golden and injected output on real QEMU ---------------------------------

QEMU = os.environ.get("HFIM_TEST_QEMU", "/opt/qemu/bin/qemu-system-riscv64")
PLUGIN = os.environ.get("HFIM_TEST_ICOUNT_PLUGIN", "")
GCC = shutil.which("riscv64-unknown-elf-gcc")


def _guest(tmp_path):
    """Prints OK and a newline on the UART, then exits through the test device."""
    src = tmp_path / "ok.S"
    lines = ["li t0,0x10000000"]
    for c in b"OK\n":
        lines += [f"li t1,{c}", "sb t1,0(t0)"]
    lines += ["lui t0,0x100", "li t1,0x5555", "sw t1,0(t0)", "1: j 1b"]
    src.write_text(".option norvc\n.text\n.globl _start\n_start:\n" + "\n".join(lines) + "\n")
    elf = tmp_path / "ok.elf"
    subprocess.run([GCC, "-nostdlib", "-nostartfiles", "-Wl,-Ttext=0x80000000",
                    "-o", str(elf), str(src)], check=True)
    return elf


@pytest.mark.live_simulator
@pytest.mark.skipif(not (os.path.exists(QEMU) and GCC and os.path.exists(PLUGIN)),
                    reason="needs QEMU, riscv64-unknown-elf-gcc and HFIM_TEST_ICOUNT_PLUGIN")
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_golden_and_injected_output_with_a_stdout_log_in_either_spelling(tmp_path, spelling):
    from fim.analysis.classifier import OutcomeClassifier
    from fim.core.qemu_controller import alloc_free_port_pair
    elf = _guest(tmp_path)
    outputs = []
    for args in (f"output={tmp_path}/gold.json",
                 f"hang_icount=1000000000,hang_trigger={tmp_path}/f.hang"):
        gdb_port, qmp_port = alloc_free_port_pair()
        q = QEMUController(elf_path=str(elf), qemu_binary=QEMU, cpu="rv64", memory="64M",
                           gdb_port=gdb_port, qmp_port=qmp_port, plugin_path=PLUGIN,
                           plugin_args=args,
                           extra_args=["-d", "guest_errors", spelling, "/dev/stdout"])
        try:
            q.start()
            q.resume_vm()
            q._process.wait(timeout=10)
            outputs.append((q.get_uart_output(wait_time=0), q._process.returncode))
        finally:
            q.stop()
    (golden, _), (run, code) = outputs
    assert golden == run == "OK\n", outputs
    assert OutcomeClassifier(golden_output=golden).classify(
        False, False, run, exit_code=code).value == "masked"


# ---- the firmware-boot thread poll -------------------------------------------

def test_a_rejection_read_by_the_firmware_thread_poll_is_not_a_breakpoint_hit():
    """3^running, then the -thread-info read brings 3^error "Command
    aborted" ahead of its own answer: all threads stopped, at reset."""
    c = GDBController(gdb_binary="/usr/bin/gdb", timeout=1, firmware_boot=True)
    c._gdbmi = MagicMock()
    c._connected = True
    sent = {}

    def write(cmd, *a, **k):
        if cmd.endswith("-exec-continue"):
            sent["token"] = int(cmd.split("-", 1)[0])
            return [{"type": "result", "message": "running", "token": sent["token"]},
                    {"type": "notify", "message": "running", "payload": {}}]
        assert cmd == "-thread-info"
        return [{"type": "log", "payload": "Cannot insert hardware breakpoint 1.\n"},
                {"type": "result", "message": "error", "token": sent["token"],
                 "payload": {"msg": "Command aborted."}},
                {"type": "result", "message": "done", "token": None,
                 "payload": {"threads": [{"id": "1", "state": "stopped"}]}}]

    c._gdbmi.write.side_effect = write
    c._gdbmi.get_gdb_response.return_value = []
    with pytest.raises(GDBError, match="infrastructure failure.*rejected the resume"):
        c.continue_execution(timeout=1.0)
