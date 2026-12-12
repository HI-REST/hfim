# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A Checkpoint restored on a multi-cluster board injects.

On PolarFire each cpu-cluster is its own GDB inferior. A fresh GDB
connection attaches only inferior 1 (the E51), and continue resumes
attached inferiors only. The restore path reconnects GDB after loadvm
and must bind the U54 cluster again; otherwise only the E51 runs after
the restore, U54_1 stays at fim_init and the trigger never fires
(GDB reports "attached=[1] threads=['1:stopped@0x800de38']").

The fake GDB here models the two facts that matter: connect() leaves only
inferior 1 attached, and "continue" moves only attached inferiors.
"""
import logging

import pytest

from fim.core.configuration.frozen import with_changes

from fim.campaigns.base_campaign import CampaignExecutionError
from fim.core.gdb_controller import GDBController

ANCHOR = 0x8000046C
E51_PC = 0x0800DE38


class FakeGDB(GDBController):
    """GDBController with the MI transport replaced by a small model of
    QEMU's gdbstub on a two-cluster board: inferior 1 has one thread
    (E51), inferior 2 has four (U54_1..4)."""

    def __init__(self, clusters=2):
        self.arch = "riscv64"
        self.xlen = None
        self.firmware_boot = clusters > 1
        self._regnum_maps = {}
        self.commands = []
        self.clusters = clusters
        self.pcs = {"1.1": E51_PC}
        if clusters > 1:
            self.pcs.update({"2.1": ANCHOR, "2.2": 0x80004FCA,
                             "2.3": 0x80005678, "2.4": 0x80005678})
        self.selected = "1.1"
        self._connected = False
        self._attached_inferiors = {1}
        self._current_inferior = 1

    # connection ---------------------------------------------------------
    def connect(self, elf_path=None):
        self.commands.append("connect")
        self._connected = True
        self._attached_inferiors = {1}
        self._current_inferior = 1
        self.selected = "1.1"

    def disconnect_without_detach(self):
        self.commands.append("disconnect_without_detach")
        self._connected = False

    def set_qemu_controller(self, qemu):
        pass

    def _check_connected(self):
        assert self._connected

    # MI -----------------------------------------------------------------
    def _execute_command(self, cmd, timeout=None):
        self.commands.append(cmd)
        if cmd.startswith("-thread-select "):
            self.selected = f"1.{cmd.split()[-1]}"
        elif '"thread ' in cmd:
            self.selected = cmd.split('"thread ')[1].rstrip('"')
        return [{"type": "result", "message": "done", "payload": {}}]

    def _is_success(self, response):
        return True

    def thread_states(self):
        return [f"{tid}:stopped@0x{pc:x}" for tid, pc in self.pcs.items()
                if int(tid.split(".")[0]) in self._attached_inferiors]

    def get_pc(self):
        return self.pcs[self.selected]

    def resume(self):
        """What -exec-continue does under schedule-multiple: every thread
        of every ATTACHED inferior runs one step past where it was."""
        for tid in self.pcs:
            if int(tid.split(".")[0]) in self._attached_inferiors:
                self.pcs[tid] += 2


class FakeCheckpointManager:
    def __init__(self):
        self.restored = []

    def restore_checkpoint(self, name):
        self.restored.append(name)
        return {"name": name, "pc": ANCHOR}

    def get_checkpoint_info(self, name):
        return {"name": name, "pc": ANCHOR}


def _campaign(tmp_path, polarfire=True):
    from fim.campaigns.register_campaign import RegisterCampaign
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
        "target_registers: [x10]\nfault_model: single_bit_flip\ntimeout: 30\n"
        "injection_mode: breakpoint\n")
    c = RegisterCampaign(str(cfg))
    c.elf_path = None
    if polarfire:
        # board.yaml as the PolarFire template declares it.
        spec = tmp_path / "board.yaml"
        spec.write_text("cpu:\n  clusters: 2\nemulation:\n  exit_device: none\n")
        c.config = with_changes(c.config, **{
            "firmware_path": "hss.elf", "num_cores": 5,
            "target_cluster": 1, "target_core": 0,
            "board_spec": str(spec),
        })
    c.run_context.ckpt_restore_name = "fim_init"
    c.gdb = FakeGDB(clusters=2 if polarfire else 1)
    c.qemu = object()
    c.checkpoint_mgr = FakeCheckpointManager()
    return c


def test_restore_binds_the_second_cluster_again(tmp_path):
    """The reconnect after loadvm attaches inferior 2 again."""
    c = _campaign(tmp_path)
    c.gdb.connect()
    c.gdb.bind_firmware_clusters(c.config)       # the cold-boot session
    assert c.gdb._attached_inferiors == {1, 2}

    c._restore_checkpoint()

    cmds = c.gdb.commands
    last_connect = len(cmds) - 1 - cmds[::-1].index("connect")
    after = cmds[last_connect:]
    assert any('attach 2' in x for x in after), after
    assert c.gdb._attached_inferiors == {1, 2}
    assert c._restored_from_checkpoint is True


def test_after_restore_the_target_hart_resumes(tmp_path):
    """The U54 stopped at the anchor runs when the campaign resumes,
    not only the E51."""
    c = _campaign(tmp_path)
    c._restore_checkpoint()
    c.gdb.resume()
    assert c.gdb.pcs["2.1"] != ANCHOR
    assert c.gdb.pcs["1.1"] != E51_PC


def test_restore_reads_the_anchor_on_the_target_hart(tmp_path, caplog):
    """The PC check reads the hart the anchor stopped, so a correct
    restore logs no PC mismatch."""
    c = _campaign(tmp_path)
    with caplog.at_level(logging.WARNING):
        c._restore_checkpoint()
    assert c.gdb.selected == "2.1"
    assert "PC mismatch" not in caplog.text


def test_pc_check_accepts_any_thread_at_the_anchor(tmp_path, caplog):
    """The selected thread is not the one at the anchor, but another
    thread is: the restore is right and nothing is reported."""
    c = _campaign(tmp_path)
    c.config = with_changes(c.config, target_core=2)                  # selects 2.3, anchor is 2.1
    with caplog.at_level(logging.WARNING):
        c._restore_checkpoint()
    assert c.gdb.selected == "2.3"
    assert "PC mismatch" not in caplog.text


def test_pc_check_refuses_when_no_thread_is_at_the_anchor(tmp_path):
    """A restore that put no thread at the anchor is refused, and the
    error says where every thread is: an injection from that state would
    start from somewhere the golden never was."""
    c = _campaign(tmp_path)
    c.gdb.pcs["2.1"] = 0x80001000
    with pytest.raises(CampaignExecutionError) as e:
        c._restore_checkpoint()
    assert "PC mismatch after checkpoint restore" in str(e.value)
    assert "2.1:stopped@0x80001000" in str(e.value)


def test_single_cluster_mismatch_is_refused_wherever_the_pc_is(tmp_path):
    """No address is special: a non-reset PC is refused like the reset
    vector of one machine."""
    for pc in (0x1000, 0x80000004, 0x20000000):
        c = _campaign(tmp_path, polarfire=False)
        c.gdb.pcs["1.1"] = pc
        with pytest.raises(CampaignExecutionError, match="PC mismatch"):
            c._restore_checkpoint()


def test_single_cluster_restore_attaches_nothing(tmp_path, caplog):
    """A single-cluster machine (C906 on virt) restores simply:
    no add-inferior, no attach, one reconnect."""
    c = _campaign(tmp_path, polarfire=False)
    c.gdb.pcs["1.1"] = ANCHOR
    with caplog.at_level(logging.WARNING):
        c._restore_checkpoint()
    assert not any("inferior" in x or "attach" in x for x in c.gdb.commands)
    assert c.gdb.commands.count("connect") == 1
    assert "PC mismatch" not in caplog.text


def test_fresh_and_restored_sessions_bind_the_same_way(tmp_path):
    """The injection's fresh connection and the reconnect after
    loadvm issue the same binding commands."""
    fresh = _campaign(tmp_path)
    fresh._connect_gdb_for_injection()
    restored = _campaign(tmp_path)
    restored._restore_checkpoint()

    def binding(cmds):
        i = len(cmds) - 1 - cmds[::-1].index("connect")
        return [x for x in cmds[i + 1:] if "inferior" in x or "attach" in x
                or "thread" in x]
    assert binding(fresh.gdb.commands) == binding(restored.gdb.commands)
    assert binding(fresh.gdb.commands)          # and it is not empty
