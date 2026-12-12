# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Evidence a run accepts must be the evidence of what happened.

- A resume is GDB's result record carrying the resume's MI token, on every
  resume path. A ^error with that token, also one after its ^running and
  while the stop is awaited, is a rejected resume: an infrastructure
  failure, never a guest timeout. A reply without the token answers some
  other command and acknowledges nothing.
- The plugin's diagnostics never share the guest's output: a campaign
  that names its own QEMU log file (-D, which can be /dev/stdout) gets no
  forced `-d plugin`.
- A launch whose hang cutoff HFIM could not see is refused: with a -D log
  and no stop witness, the marker is the only signal left, so its
  directory must exist and be writable.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController


def _gdb(first, later=()):
    """A connected controller over a fake GDB that echoes MI tokens. first
    answers the command; later batches tagged "own" carry the token of the
    resume that is in flight (GDB's second answer to the same command)."""
    c = GDBController(gdb_binary="/usr/bin/gdb", timeout=1)
    c._gdbmi = MagicMock()
    c._connected = True

    def tag(recs, tok):
        return [dict(r, token=tok) if r.get("type") == "result" and r.pop("own", True) else r
                for r in (dict(x) for x in recs)]

    def write(cmd, *a, **k):
        tok = cmd.split("-", 1)[0]
        return tag(first, int(tok) if tok.isdigit() else None)

    pending = [list(b) for b in later]
    c._gdbmi.write.side_effect = write
    c._gdbmi.get_gdb_response.side_effect = (
        lambda **k: tag(pending.pop(0), getattr(c, "_resume_token", None)) if pending else [])
    return c


RUN = {"type": "result", "message": "running", "payload": None}
NOTIFY_RUN = {"type": "notify", "message": "running", "payload": {}}
ABORTED = {"type": "result", "message": "error", "payload": {"msg": "Command aborted."}}
INSERT = {"type": "log", "message": None,
          "payload": "Cannot insert hardware breakpoint 2.\n"}


# ---- item 3: resume rejections on every path --------------------------------

def test_an_abort_after_running_while_awaiting_the_stop_is_an_infrastructure_failure():
    """2^running, *running, then 2^error "Command aborted" (a deferred
    hardware breakpoint): the target never ran, so the wait for the stop
    must not run out into a guest timeout."""
    gdb = _gdb([RUN, NOTIFY_RUN], later=[[INSERT, ABORTED]])
    t0 = time.time()
    with pytest.raises(GDBError, match="infrastructure failure.*rejected the resume"):
        gdb.continue_execution(timeout=1.0)
    assert time.time() - t0 < 0.9


def test_an_untagged_running_does_not_acknowledge_a_resume():
    """A ^running without the resume's token answers an earlier command;
    GDB never answered this resume."""
    gdb = _gdb([dict(RUN, own=False)])
    with pytest.raises(GDBError, match="infrastructure failure.*did not acknowledge"):
        gdb.continue_execution(timeout=0.3)


def test_the_trigger_helper_reports_a_rejected_resume(tmp_path):
    """The icount and PC-hit trigger path resumed with an untagged
    -exec-continue and swallowed every error, so a rejected resume waited
    out the trigger budget and was reported as the guest's timeout."""
    gdb = _gdb([RUN, NOTIFY_RUN], later=[[INSERT, ABORTED]])
    c = SimpleNamespace(
        gdb=gdb, qemu=SimpleNamespace(get_exit_status=lambda: (False, None)),
        logger=MagicMock(), _record_stall=lambda *a, **k: None)
    with pytest.raises(CampaignExecutionError,
                       match="infrastructure failure.*rejected the resume"):
        BaseCampaign._run_to_plugin_trigger(
            c, str(tmp_path / "never.trigger"), 1.0, "instruction 12000")
    sent = [call.args[0] for call in gdb._gdbmi.write.call_args_list]
    assert sent and all(cmd.split("-", 1)[0].isdigit() for cmd in sent), sent


def test_the_trigger_helper_reports_a_resume_rejected_at_once(tmp_path):
    gdb = _gdb([dict(ABORTED)])
    c = SimpleNamespace(
        gdb=gdb, qemu=SimpleNamespace(get_exit_status=lambda: (False, None)),
        logger=MagicMock(), _record_stall=lambda *a, **k: None)
    with pytest.raises(CampaignExecutionError,
                       match="infrastructure failure.*rejected the resume"):
        BaseCampaign._run_to_plugin_trigger(
            c, str(tmp_path / "never.trigger"), 1.0, "instruction 12000")


def test_another_commands_error_is_not_a_hardware_resume_abort():
    """The per-hart resume (send_continue + confirm_continue) takes only
    the records with its own token: an untagged ^error after its ^running
    answers another command."""
    gdb = _gdb([RUN], later=[[NOTIFY_RUN], [dict(ABORTED, own=False)]])
    gdb.resume()
    gdb = _gdb([RUN], later=[[NOTIFY_RUN], [INSERT, ABORTED]])
    with pytest.raises(GDBError, match="aborted after"):
        gdb.resume()


# ---- item 1: plugin diagnostics stay off the guest output ------------------

def _qemu(tmp_path, extra_args=(), plugin_args=None):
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
    return [cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "-d"]


def test_a_d_file_on_stdout_gets_no_forced_plugin_log(tmp_path):
    """-D /dev/stdout plus a forced -d plugin printed [icount] lines into
    the UART, and the run classified as SDC."""
    cmd = _qemu(tmp_path, ["-D", "/dev/stdout"])._build_qemu_command()
    assert _masks(cmd) == [], cmd


def test_a_campaign_mask_with_a_d_file_is_left_as_given(tmp_path):
    cmd = _qemu(tmp_path, ["-d", "in_asm", "-D", "/dev/stdout"])._build_qemu_command()
    assert _masks(cmd) == ["in_asm"], cmd


def test_without_a_d_file_the_plugin_log_still_goes_to_stderr(tmp_path):
    assert _masks(_qemu(tmp_path)._build_qemu_command()) == ["plugin"]
    assert _masks(_qemu(tmp_path, ["-d", "int"])._build_qemu_command()) == ["int,plugin"]


# ---- item 5: a cutoff HFIM could not see is refused at launch --------------

def _hang_args(marker, witness=None):
    args = f"output=/tmp/counts,hang_icount=100,hang_trigger={marker}"
    return args + (f",witness={witness}" if witness else "")


@pytest.fixture
def no_launch(monkeypatch):
    """Popen refuses, so a launch that passes the check stops right there."""
    def refuse(*a, **k):
        raise OSError("not launched in this test")
    monkeypatch.setattr("fim.core.qemu_controller.subprocess.Popen", refuse)


def test_a_d_log_without_witness_and_an_unwritable_marker_is_refused(tmp_path, no_launch):
    q = _qemu(tmp_path, ["-D", "/tmp/private-qemu.log"],
              _hang_args(tmp_path / "absent" / "hang"))
    with pytest.raises(RuntimeError, match="infrastructure failure: hang cutoff unverifiable"):
        q.start()
    assert q._process is None


def test_a_d_log_without_witness_and_a_writable_marker_launches(tmp_path, no_launch):
    q = _qemu(tmp_path, ["-D", "/tmp/private-qemu.log"],
              _hang_args(tmp_path / "hang"))
    with pytest.raises(RuntimeError, match="Failed to start QEMU"):
        q.start()


def test_a_witness_or_a_stderr_log_is_a_readable_cutoff_signal(tmp_path, no_launch):
    marker = tmp_path / "absent" / "hang"
    for q in (_qemu(tmp_path, ["-D", "/tmp/q.log"],
                    _hang_args(marker, witness=tmp_path / "w")),
              _qemu(tmp_path, [], _hang_args(marker))):
        with pytest.raises(RuntimeError, match="Failed to start QEMU"):
            q.start()
