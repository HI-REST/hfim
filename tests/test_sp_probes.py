# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""sp-probe capture: exact stack envelope for the golden run."""

from unittest.mock import Mock

import pytest

from fim.scripts.run_golden import GoldenRunner, GoldenRunError
from fim.utils.sp_probes import sp_probe_addresses, writes_sp_downward


@pytest.mark.parametrize("inst,expected", [
    ("addi\tsp,sp,-112", True),
    ("c.addi16sp\tsp,-272", True),
    ("addi\tsp,sp,272", False),
    ("add\tsp,sp,-16", True),
    ("add\tsp,sp,112", False),
    ("add\tsp,sp,574 # 0x80008260", False),
    ("add\tsp,sp,a5", True),
    ("c.addi16sp\tsp,32", False),
    ("sub\tsp,sp,a5", True),
    ("mv\tsp,s0", True),
    ("csrrw\tsp,mscratch,sp", True),
    ("sw\tsp,12(a0)", False),
    ("c.swsp\tra,12(sp)", False),
    ("lw\ta5,12(sp)", False),
    ("addi\ta0,sp,16", False),
    ("jr\tsp", False),
    ("ret", False),
])
def test_writes_sp_downward(inst, expected):
    assert writes_sp_downward(inst) is expected


def test_probe_is_next_instruction_address():
    insns = [
        (0x100, "addi\tsp,sp,-16"),
        (0x102, "sw\tra,12(sp)"),
        (0x104, "addi\tsp,sp,16"),
        (0x106, "c.addi16sp\tsp,-272"),
    ]
    # the last instruction has no known successor, so only 0x102 is probed
    assert sp_probe_addresses(insns) == [0x102]


# _start .. predict of the sample18 micro_cnn ELF as printed by GDB 13
# (gdb-multiarch in hfim-sim-qemu:9.2.2), which uses the "add" alias.
_GDB13_MICRO_CNN = [
    (0x80000022, "auipc\tsp,0x8"),
    (0x80000026, "add\tsp,sp,574 # 0x80008260"),
    (0x8000002a, "nop"),
    (0x80000034, "add\tsp,sp,-16"),
    (0x80000036, "sd\tra,8(sp)"),
    (0x80000040, "add\tsp,sp,16"),
    (0x80000042, "ret"),
    (0x800001c4, "add\tsp,sp,-112"),
    (0x800001c6, "sd\tra,104(sp)"),
    (0x800002e4, "add\tsp,sp,112"),
    (0x800002e6, "ret"),
]


def test_gdb13_add_alias_and_auipc_completion():
    # epilogues (add sp,sp,+N) are not probed; the auipc partial value is
    # skipped and the completed __stack_top is probed instead
    assert sp_probe_addresses(_GDB13_MICRO_CNN) == [0x8000002a, 0x80000036, 0x800001c6]


def test_lone_upper_imm_is_probed():
    insns = [(0x0, "lui\tsp,0x80010"), (0x4, "nop"), (0x8, "nop")]
    assert sp_probe_addresses(insns) == [0x4]


def _runner(probes, max_hits=10):
    r = GoldenRunner.__new__(GoldenRunner)
    r._sp_probes = set(probes)
    r._sp_probe_hits = 0
    r._sp_probe_min = None
    r.sp_probe_max_hits = max_hits
    r.gdb = Mock()
    r.gdb.is_connected.return_value = True
    return r


def test_probe_stops_track_exact_minimum():
    top = 0x80008260
    r = _runner({0x10, 0x20, 0x30})
    for pc, sp in [(0x10, top - 16), (0x20, top - 128), (0x30, top - 400),
                   (0x10, top - 16)]:
        r.gdb.get_pc.return_value = pc
        r.gdb.read_register.return_value = sp
        assert r._is_pure_sp_probe_stop("breakpoint-hit") is True
    assert r._sp_probe_min == top - 400
    assert r._sp_probe_hits == 4


def test_non_probe_stop_is_not_swallowed():
    r = _runner({0x10})
    r.gdb.get_pc.return_value = 0x99
    assert r._is_pure_sp_probe_stop("breakpoint-hit") is False
    assert r._sp_probe_hits == 0


def test_hit_budget_fails_loudly():
    r = _runner({0x10}, max_hits=1)
    r.gdb.get_pc.return_value = 0x10
    r.gdb.read_register.return_value = 0x80008000
    r._is_pure_sp_probe_stop("breakpoint-hit")
    with pytest.raises(GoldenRunError, match="probe stops"):
        r._is_pure_sp_probe_stop("breakpoint-hit")


# -- the probe pass and when it runs -----------------------------------------

from fim.campaigns.fault_plan import needs_stack_envelope  # noqa: E402

_LIVE = {"target_types": ["memory"], "section": ".stack-live", "injection_mode": "icount"}


@pytest.mark.parametrize("changes,expected", [
    ({}, True),
    ({"injection_mode": "timer"}, True),
    ({"section": None, "memory_start": ".stack-live"}, True),
    ({"simulator_backend": "qemu"}, True),
    ({"injection_mode": "breakpoint"}, False),
    ({"section": ".data"}, False),
    ({"target_types": ["register"]}, False),
    ({"memory_random_fallback": True}, False),
    ({"simulator_backend": "ovp"}, False),
    ({"simulator_backend": "gem5-se"}, False),
    ({"simulator_backend": "hardware"}, False),
])
def test_which_campaigns_need_the_envelope(changes, expected):
    assert needs_stack_envelope({**_LIVE, **changes}) is expected


class _ProbeGdb:
    """Stops at the probes in order, then at fim_exit."""

    def __init__(self, stops, fim_exit):
        self.stops = list(stops) + [(fim_exit, 0x80008000)]
        self.pc = self.sp = None

    def continue_execution(self, timeout, uart_patterns=None):
        self.pc, self.sp = self.stops.pop(0)
        return "breakpoint-hit"

    def is_connected(self):
        return True

    def get_pc(self):
        return self.pc

    def read_register(self, name):
        return self.sp


def test_probe_pass_is_a_run_of_its_own(monkeypatch):
    """The probes run in a pass before the timed Golden and leave nothing
    behind: the Golden after it starts fresh controllers with no probes."""
    top, fim_exit = 0x80008260, 0x500
    r = GoldenRunner.__new__(GoldenRunner)
    r._sp_probes, r._sp_probe_hits, r._sp_probe_min = set(), 0, None
    r.sp_probe_max_hits, r.timeout, r._stop_breakpoints = 100, 5, ["*0x500"]
    r.logger = Mock()
    gdb = _ProbeGdb([(0x10, top - 16), (0x20, top - 400), (0x10, top - 16)], fim_exit)
    cleaned = []

    def init():
        r.gdb, r.qemu, r.fim_exit_addr = gdb, Mock(), fim_exit

    def install():
        r._sp_probes.update({0x10, 0x20})

    monkeypatch.setattr(r, "_initialize_controllers", init, raising=False)
    monkeypatch.setattr(r, "_install_sp_probes", install, raising=False)
    monkeypatch.setattr(r, "_cleanup", lambda: cleaned.append(True), raising=False)
    spec = Mock()
    spec.golden_completion_patterns.return_value = None

    r._measure_sp_envelope(spec)

    assert r._sp_probe_min == top - 400
    assert r._sp_probe_hits == 3
    assert not gdb.stops, "the pass ran to fim_exit"
    assert cleaned and r.gdb is None and r.qemu is None
    assert r._stop_breakpoints == []

