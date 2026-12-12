# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Evidence a run accepts must be the evidence of what happened.

- A resume is GDB's result record carrying the resume's MI token, on every
  resume path. A ^error with that token, also one after its ^running and
  while the stop is awaited, is a rejected resume: an infrastructure
  failure, never a guest timeout. A reply without the token answers some
  other command and acknowledges nothing.
"""

import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError
from fim.core.gdb_controller import GDBController, GDBError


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
