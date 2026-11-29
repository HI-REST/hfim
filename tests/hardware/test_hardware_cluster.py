# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ClusterSession: one GDB connection per hart, the group halt done by hfim."""

import pytest

from fim.core.hardware_cluster import ClusterSession
from fim.core.hardware_spec import HardwareSpecError, from_sections
from tests.hardware.fakes import LOOP
from tests.hardware.test_hardware_pc_trigger import _pc_controller, _stage


class Hart:
    """One connection to one hart, scripted. `stops_after` is how many
    wait_stop looks pass before it reports a stop on its own; `stopped_on_own`
    makes a halt request find a stop report already waiting."""

    def __init__(self, n, log, stops_after=None, stopped_on_own=None, pc=0x100):
        self.n, self.log = n, log
        self.stops_after = stops_after
        self.stopped_on_own = stopped_on_own
        self.state, self.pc = "stopped", pc
        self.regs = {}
        self.exit_code = None
        self.steps = True
        self.board = {}          # probe-server target name -> Hart
        self.reports = []        # stop reports waiting on this connection

    def _say(self, what):
        self.log.append(f"{what} {self.n}")

    def connect(self): self._say("connect")
    def disconnect(self): self._say("disconnect")
    def monitor(self, c):
        self._say(f"monitor {c}")
        if c == "step" and self.steps:
            self.pc += 2
        for part in c.split("; "):
            if part.endswith(" arp_halt"):
                target = self.board.get(part.split()[0])
                if target is not None and target.state == "running":
                    target.state = "stopped"
                    target.reports.append("signal-received")
        return ""
    def load(self): self._say("load")
    def refresh(self): self._say("refresh")
    def threads(self): return [(1, self.state, self.pc)]
    def read_register(self, name): return self.regs.get(name, self.n)
    def write_register(self, name, value): self.regs[name] = value
    def write_csr(self, name, value): self.regs[name] = value
    def register_bits(self): return 64
    def read_memory(self, a, size): self._say("read_memory"); return b"\0" * size
    def write_memory(self, a, v, size): self._say("write_memory")
    def exit_code_at(self, address): return self.exit_code
    def set_breakpoint(self, a, ignore_count=0): self._say(f"break {a:#x}"); return 10 + self.n
    def delete_breakpoints(self): self._say("delete")

    def send_resume(self):
        self._say("send_resume")
        self.state = "running"
        return float(self.n), f"pending{self.n}"

    def confirm_resume(self, pending):
        assert pending == f"pending{self.n}"
        self._say("confirm_resume")

    def wait_stop(self, timeout):
        if self.reports:
            return self.reports.pop(0)
        if self.state == "running" and self.stops_after is not None:
            if self.stops_after == 0:
                self.state = "stopped"
                return "breakpoint-hit"
            self.stops_after -= 1
        return None

    def request_halt(self, timeout=5.0):
        self._say("request_halt")
        if self.stopped_on_own:
            self.state = "stopped"
            return self.stopped_on_own
        return None

    def await_halt(self, timeout=5.0):
        self._say("await_halt")
        self.state = "stopped"
        return "interrupted"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.001
        return self.t


def _cluster(per_hart=None):
    per_hart = per_hart or {}
    log = []
    harts = [Hart(i, log, **per_hart.get(i, {})) for i in range(4)]
    names = [f"cpu{i}" for i in range(4)]
    for h in harts:
        h.board = dict(zip(names, harts))
    return ClusterSession(harts, [1, 2, 3, 4], step_command="step", probe_targets=names,
                          halt_command="{target} arp_halt", clock=Clock()), harts, log


def test_resume_sends_to_every_hart_before_reading_an_answer():
    c, _, log = _cluster()
    assert c.resume() == 0.0             # when the first continue went out
    assert log == ["send_resume 0", "send_resume 1", "send_resume 2", "send_resume 3",
                   "confirm_resume 0", "confirm_resume 1", "confirm_resume 2",
                   "confirm_resume 3"]


def test_first_stop_halts_the_others_through_the_probe_server():
    """The others are halted by name through the stopped hart's connection,
    not by a GDB interrupt (which can cross a stop of their own)."""
    c, harts, log = _cluster({2: {"stops_after": 3}})
    c.resume()
    log.clear()
    assert c.wait_stop(1.0) == "breakpoint-hit"
    assert log == ["monitor cpu0 arp_halt; cpu1 arp_halt; cpu3 arp_halt 2"]
    assert all(h.state == "stopped" for h in harts)
    assert c.halt_spread_s > 0


def test_a_hart_that_stopped_on_its_own_keeps_its_report():
    """Two harts at a breakpoint together: the halt of the second one is a
    no-op and its own report is the one read."""
    c, harts, log = _cluster({0: {"stops_after": 0}, 1: {"stops_after": 0}})
    c.resume()
    log.clear()
    assert c.wait_stop(1.0) == "breakpoint-hit"
    assert harts[1].reports == [] and all(h.state == "stopped" for h in harts)


def test_with_no_hart_stopped_the_first_is_interrupted_then_the_others_by_name():
    c, harts, log = _cluster()
    c.resume()
    log.clear()
    assert c.interrupt() == "interrupted"
    assert log[:2] == ["request_halt 0", "await_halt 0"]
    assert log[2:] == ["monitor cpu1 arp_halt; cpu2 arp_halt; cpu3 arp_halt 0"]
    assert all(h.state == "stopped" for h in harts)


def test_a_hart_the_probe_server_cannot_halt_is_a_run_error():
    from fim.core.hardware_simulator import HardwareRunError
    c, harts, _ = _cluster({0: {"stops_after": 0}})
    c.resume()
    harts[3].board = {}                      # its name halts nothing
    harts[0].board = {"cpu1": harts[1], "cpu2": harts[2], "cpu3": Hart(9, [])}
    with pytest.raises(HardwareRunError, match="hart 4 reported no stop"):
        c.wait_stop(1.0)


def test_no_stop_within_the_timeout_leaves_the_cluster_running():
    c, harts, log = _cluster()
    c.resume()
    log.clear()
    assert c.wait_stop(0.01) is None
    assert log == [] and all(h.state == "running" for h in harts)


def test_threads_registers_and_breakpoints_are_per_hart():
    c, harts, log = _cluster()
    harts[3].pc = 0x200
    assert c.threads() == [(1, "stopped", 0x100), (2, "stopped", 0x100),
                           (3, "stopped", 0x100), (4, "stopped", 0x200)]
    c.select_thread(3)
    c.write_register("t6", 7)
    assert harts[2].regs == {"t6": 7} and c.read_register("t6") == 7
    assert c.set_breakpoint(0x400) == 10
    assert [m for m in log if m.startswith("break")] == [f"break 0x400 {i}" for i in range(4)]
    with pytest.raises(ValueError):
        c.select_thread(9)


def test_shared_memory_load_and_monitor_go_through_the_first_connection():
    c, harts, log = _cluster()
    c.select_thread(4)
    c.read_memory(0x80000000, 4)
    c.write_memory(0x80000000, 1, 4)
    c.load()
    c.monitor("reset halt")
    assert log == ["read_memory 0", "write_memory 0", "load 0", "monitor reset halt 0",
                   "refresh 0", "refresh 1", "refresh 2", "refresh 3"]


def test_harts_on_a_breakpoint_are_stepped_off_in_hardware_before_a_resume():
    """GDB would step over in software, with a breakpoint instruction in
    shared memory that the other harts hit; the probe server steps instead."""
    c, harts, log = _cluster()
    harts[1].pc = harts[3].pc = 0x400
    c.set_breakpoint(0x400)
    log.clear()
    c.resume()
    assert log[:4] == ["monitor step 1", "refresh 1", "monitor step 3", "refresh 3"]
    assert harts[1].pc == harts[3].pc == 0x402 and harts[0].pc == 0x100
    c.delete_breakpoints()
    harts[2].pc = 0x400
    log.clear()
    c.resume()
    assert not any(m.startswith("monitor") for m in log)


def test_a_hart_the_step_does_not_move_is_a_run_error():
    from fim.core.hardware_simulator import HardwareRunError
    c, harts, _ = _cluster()
    harts[0].pc, harts[0].steps = 0x400, False
    c.set_breakpoint(0x400)
    with pytest.raises(HardwareRunError, match="did not move"):
        c.resume()


def test_a_hart_with_no_thread_state_is_asked_again_then_an_error():
    """A failed thread read is not "elsewhere": a hart on the breakpoint read
    that way would be neither counted nor stepped off."""
    from fim.core.hardware_simulator import HardwareRunError
    c, harts, _ = _cluster()
    answers = [[], [(1, "stopped", 0x400)]]
    harts[2].threads = lambda: answers.pop(0)
    assert c.threads()[2] == (3, "stopped", 0x400)
    harts[2].threads = lambda: []
    with pytest.raises(HardwareRunError, match="hart 3: GDB reported no thread state"):
        c.threads()
    c.set_breakpoint(0x400)
    with pytest.raises(HardwareRunError, match="no thread state"):
        c.resume()


def test_exit_code_comes_from_the_hart_at_fim_exit():
    c, harts, _ = _cluster()
    harts[2].exit_code = 3
    assert c.exit_code_at(0x500) == 3


# board.yaml --------------------------------------------------------------

def _debug(**debug):
    if "ports" in debug:
        debug.setdefault("step", "step")
        debug.setdefault("probe_targets", [f"cpu{i}" for i in range(len(debug["ports"]))])
        debug.setdefault("halt_command", "{target} arp_halt")
    return {"debug": {"host": "127.0.0.1", **debug}}


def test_ports_give_one_thread_per_hart():
    spec = from_sections(_debug(ports=[3344, 3355, 3366, 3377]))
    assert spec.ports == [3344, 3355, 3366, 3377] and spec.threads == [1, 2, 3, 4]
    assert spec.port == 3344 and spec.station == "127.0.0.1:3344"


@pytest.mark.parametrize("debug, words", [
    (dict(port=3333, ports=[3344], threads=[1]), "exclude each other"),
    (dict(ports=[3344, 3355], threads=[1]), "one thread id per hart"),
    (dict(ports=[3344, 3355], breakpoints="software"), "shared memory"),
    (dict(ports=[]), "non-empty"),
    (dict(ports=[3344], step=""), "debug.step is required"),
    (dict(ports=[3344, 3355], probe_targets=["a"]), "one probe-server target name per port"),
    (dict(ports=[3344], halt_command="halt"), "debug.halt_command is required"),
])
def test_ports_are_validated(debug, words):
    with pytest.raises(HardwareSpecError, match=words):
        from_sections(_debug(**debug))


# hits are arrivals ---------------------------------------------------------

def test_a_hit_is_an_arrival_not_a_stop(make_controller, station):
    """Two harts reach the PC in every stop there: the golden counts ten
    arrivals over five stops, and hit 3 is the second hart of the second
    stop. The count does not depend on how the harts line up."""
    ctrl, _, _ = _pc_controller(make_controller, station, board_kwargs={"harts_at_loop": 2})
    g = ctrl.run_golden(timeout=10)
    assert g.trace["window_hits"] == {hex(LOOP): 10}
    assert g.trace["window_hits_simultaneous"] is True
    ctrl.cleanup()

    ctrl, board, _ = _pc_controller(make_controller, station, board_kwargs={"harts_at_loop": 2})
    run = _stage(ctrl, hit=3)
    assert run.error_message is None, run.stats["injection_report"]
    assert board.bp_hits[LOOP] == 2
    assert run.stats["injection_report"]["threads_at_pc"] == [1, 2]
    ctrl.cleanup()


# a halt request that crosses a stop ------------------------------------------

BP = {"reason": "breakpoint-hit"}
SIGINT = {"reason": "signal-received", "signal-name": "SIGINT"}


class ScriptedGdb:
    """GDB's answers for one connection. `on_continue` holds the stops the
    probe server reports right after each continue; `on_interrupt` the stop
    that answers an interrupt."""

    def __init__(self):
        self.events, self.on_continue, self.on_interrupt = [], [], SIGINT
        self.continues = self.interrupts = 0

    def clear_stop_events(self): self.events = []
    def send_continue(self):
        self.continues += 1
        if self.on_continue:
            self.events.append(self.on_continue.pop(0))
        return []
    def confirm_continue(self, sent, timeout=None): pass
    def send_interrupt(self, timeout=None):
        self.interrupts += 1
        self.events.append(self.on_interrupt)
    def take_stop(self, timeout):
        return self.events.pop(0) if self.events else None


def _session(gdb):
    from fim.core.hardware_simulator import GdbSession
    return GdbSession("gdb", "127.0.0.1", 1, "x.elf", controller=gdb, clock=Clock())


def test_a_crossed_halt_request_is_absorbed_at_the_next_resume():
    """The rig, live: hfim asked a hart to halt as it reached progress();
    GDB answered with the breakpoint, and the interrupt stopped the hart
    again right after the next continue. That leftover is not a stop."""
    gdb = ScriptedGdb()
    s = _session(gdb)
    gdb.on_interrupt = BP
    assert s.request_halt() is None and s.await_halt() == "interrupted"
    gdb.on_continue = [SIGINT]
    s.resume()
    assert gdb.continues == 2            # the leftover, then the real continue
    assert s.wait_stop(0.01) is None     # the hart runs; nothing to report


def test_an_answered_halt_leaves_nothing_pending():
    gdb = ScriptedGdb()
    s = _session(gdb)
    assert s.request_halt() is None and s.await_halt() == "interrupted"
    s.resume()
    assert gdb.continues == 1


def test_a_real_stop_before_the_leftover_is_kept():
    gdb = ScriptedGdb()
    s = _session(gdb)
    gdb.on_interrupt = BP
    s.request_halt(), s.await_halt()
    gdb.on_continue = [BP, SIGINT]       # a breakpoint at once, the leftover after
    s.resume()
    assert s.wait_stop(0.01) == "breakpoint-hit"
    s.resume()                           # the leftover comes now, and is resumed past
    assert gdb.continues == 3 and s.wait_stop(0.01) is None


def test_a_leftover_that_never_comes_is_forgotten():
    gdb = ScriptedGdb()
    s = _session(gdb)
    gdb.on_interrupt = BP
    s.request_halt(), s.await_halt()
    s.resume()
    s.resume()
    assert gdb.continues == 2            # the second resume does not wait again
