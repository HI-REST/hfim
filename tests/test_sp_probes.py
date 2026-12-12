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


def _runner(probes, deadline=None):
    r = GoldenRunner.__new__(GoldenRunner)
    r._sp_probes = set(probes)
    r._sp_probe_hits = 0
    r._sp_probe_min = None
    r.sp_probe_budget = 1800
    r._sp_probe_deadline = deadline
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


def test_time_budget_fails_loudly():
    r = _runner({0x10}, deadline=0.0)   # long past
    r.gdb.get_pc.return_value = 0x10
    r.gdb.read_register.return_value = 0x80008000
    with pytest.raises(GoldenRunError, match="budget.*breakpoint"):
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
    r.sp_probe_budget, r.timeout, r._stop_breakpoints = 100, 5, ["*0x500"]
    r._sp_probe_deadline = None
    r.logger = Mock()
    gdb = _ProbeGdb([(0x10, top - 16), (0x20, top - 400), (0x10, top - 16)], fim_exit)
    cleaned = []

    def init():
        r.gdb, r.qemu, r.fim_exit_addr = gdb, Mock(), fim_exit

    def install():
        r._sp_probes.update({0x10, 0x20})

    monkeypatch.setattr(r, "_initialize_controllers", init, raising=False)
    monkeypatch.setattr(r, "_install_gdb_sp_probes", lambda: install() or False, raising=False)
    monkeypatch.setattr(r, "_cleanup", lambda: cleaned.append(True), raising=False)
    spec = Mock()
    spec.golden_completion_patterns.return_value = None

    r._measure_sp_envelope(spec)

    assert r._sp_probe_min == top - 400
    assert r._sp_probe_hits == 3
    assert not gdb.stops, "the pass ran to fim_exit"
    assert cleaned and r.gdb is None and r.qemu is None
    assert r._stop_breakpoints == []



# -- probes GDB handles itself ------------------------------------------------

import sys  # noqa: E402
import types  # noqa: E402

from fim.core.gdb_controller import GDBError  # noqa: E402
from fim.utils.sp_probes import (GDB_REPORT, GDB_TRACKER, gdb_tracker_commands,  # noqa: E402
                                 parse_gdb_report)


def test_tracker_keeps_the_minimum_and_never_stops(monkeypatch):
    """GDB_TRACKER, run against a stand-in gdb module: every probe resumes
    (stop() is False) and the class keeps the hit count and lowest sp."""
    frame = Mock()
    fake = types.SimpleNamespace(Breakpoint=type("Breakpoint", (), {
        "__init__": lambda self, spec, internal=False: None}),
        selected_frame=lambda: frame)
    monkeypatch.setitem(sys.modules, "gdb", fake)
    scope = {}
    exec(GDB_TRACKER, scope)
    probe = scope["HfimSpProbe"]("*0x10", internal=True)
    for sp in (0x80004280, 0, 0x80003e20, 0x80004000):
        frame.read_register.return_value = sp
        assert probe.stop() is False
    assert scope["HfimSpProbe"].hits == 4
    assert scope["HfimSpProbe"].low == 0x80003e20   # 0 (sp not set yet) ignored


def test_tracker_commands_define_once_and_batch_the_probes():
    cmds = gdb_tracker_commands(range(0x100, 0x100 + 2 * 450, 2), per_command=200)
    assert cmds[0].startswith("python import base64; exec(")
    assert len(cmds) == 1 + 3               # 450 probes in batches of 200
    assert cmds[1].count("HfimSpProbe(") == 200 and "*0x100'" in cmds[1]
    assert '"' not in "".join(cmds)         # safe inside the MI console string


def test_report_parsing():
    assert parse_gdb_report("~HFIM_SP 13513 2147499552\n") == (13513, 0x80003e20)
    assert parse_gdb_report("HFIM_SP 0 0") == (0, None)
    with pytest.raises(ValueError):
        parse_gdb_report("Python Exception")


def _pass_runner(monkeypatch, gdb):
    r = GoldenRunner.__new__(GoldenRunner)
    r._sp_probes, r._sp_probe_hits, r._sp_probe_min = set(), 0, None
    r.sp_probe_budget, r.timeout, r._stop_breakpoints = 100, 5, []
    r._sp_probe_deadline = None
    r.logger = Mock()

    def init():
        r.gdb, r.qemu, r.fim_exit_addr = gdb, Mock(), 0x500

    monkeypatch.setattr(r, "_initialize_controllers", init, raising=False)
    monkeypatch.setattr(r, "_sp_probe_addresses", lambda: [0x10, 0x20], raising=False)
    monkeypatch.setattr(r, "_cleanup", lambda: None, raising=False)
    return r


def test_gdb_side_pass_needs_one_continue(monkeypatch):
    """With Python in GDB the whole pass is one continue to fim_exit; the
    hit count and minimum come from GDB's report."""
    gdb = Mock()
    gdb.console.side_effect = lambda cmd, timeout=None: (
        "HFIM_SP 13513 2147499552\n" if cmd == GDB_REPORT else "")
    gdb.continue_execution.return_value = "breakpoint-hit"
    gdb.get_pc.return_value = 0x500
    r = _pass_runner(monkeypatch, gdb)
    spec = Mock()
    spec.golden_completion_patterns.return_value = None
    r._measure_sp_envelope(spec)
    assert gdb.continue_execution.call_count == 1
    assert gdb.continue_execution.call_args.kwargs["timeout"] > 5   # the budget, not self.timeout
    gdb.set_breakpoint.assert_not_called()
    assert (r._sp_probe_hits, r._sp_probe_min) == (13513, 0x80003e20)


def test_without_python_hfim_handles_the_probes(monkeypatch):
    gdb = Mock()
    gdb.console.side_effect = GDBError("Python scripting is not supported")
    r = _pass_runner(monkeypatch, gdb)
    r.gdb = gdb
    assert r._install_gdb_sp_probes() is False
    assert r._sp_probes == {0x10, 0x20}
    assert gdb.set_breakpoint.call_count == 2


def test_budget_cut_wait_names_the_budget(monkeypatch):
    """GDB raises when the continue outlives the budget; the pass turns that
    into the budget message, not a bare GDB timeout."""
    gdb = Mock()
    gdb.console.return_value = ""
    r = _pass_runner(monkeypatch, gdb)
    r.sp_probe_budget = 0.5

    def slow(timeout, uart_patterns=None):
        import time as _t
        _t.sleep(timeout)
        raise GDBError(f"Timeout waiting for stop notification ({timeout}s)")

    gdb.continue_execution.side_effect = slow
    spec = Mock()
    spec.golden_completion_patterns.return_value = None
    with pytest.raises(GoldenRunError, match="budget"):
        r._measure_sp_envelope(spec)


# -- per architecture -----------------------------------------------------------
#
# What gdb-multiarch 15 (hfim-sim-qemu:9.2.4) prints for an AArch64 object
# assembled from: sub sp,sp,#16; stp x29,x30,[sp,#-64]!; mov x29,sp;
# str x19,[sp,#-16]!; sub sp,sp,x1; add sp,sp,#32; str x0,[sp,#8];
# stp x1,x2,[sp,#16]; ldp x29,x30,[sp],#64; ldr x19,[sp],#16; mov sp,x29;
# add x0,sp,#16; ret; nop.
_GDB_AARCH64 = [
    (0x00, "sub\tsp, sp, #0x10"),
    (0x04, "stp\tx29, x30, [sp, #-64]!"),
    (0x08, "mov\tx29, sp"),
    (0x0c, "str\tx19, [sp, #-16]!"),
    (0x10, "sub\tsp, sp, x1"),
    (0x14, "add\tsp, sp, #0x20"),
    (0x18, "str\tx0, [sp, #8]"),
    (0x1c, "stp\tx1, x2, [sp, #16]"),
    (0x20, "ldp\tx29, x30, [sp], #64"),
    (0x24, "ldr\tx19, [sp], #16"),
    (0x28, "mov\tsp, x29"),
    (0x2c, "add\tx0, sp, #0x10"),
    (0x30, "ret"),
    (0x34, "nop"),
]


def _arch_runner(arch, insns):
    r = GoldenRunner.__new__(GoldenRunner)
    r._arch_name = arch
    r.fim_exit_addr = None
    r.logger = Mock()
    r.elf_parser = Mock()
    r.elf_parser.get_executable_sections.return_value = {".text": (0, 0x38)}
    r.gdb = Mock()
    r.gdb.disassemble_range.return_value = insns
    return r


def test_aarch64_pre_indexed_stores_and_sub_are_probed():
    """A pre-indexed store lowers sp as it writes back; the probe follows
    it. Plain stores, post-indexed loads and add #imm cannot lower sp."""
    r = _arch_runner("aarch64", _GDB_AARCH64)
    assert r._sp_probe_addresses() == [0x04, 0x08, 0x10, 0x14, 0x2c]


def test_riscv_probes_are_unchanged_by_the_arch_dispatch():
    r = _arch_runner("riscv64", _GDB13_MICRO_CNN)
    assert r._sp_probe_addresses() == [0x8000002a, 0x80000036, 0x800001c6]


@pytest.mark.parametrize("arch", ["arm", "x86_64", "mips"])
def test_an_arch_without_sp_patterns_refuses_the_exact_envelope(arch):
    """An instruction set whose sp writes HFIM does not recognise cannot
    give an exact minimum: the golden stops instead of publishing one."""
    r = _arch_runner(arch, _GDB_AARCH64)
    with pytest.raises(GoldenRunError, match="exact stack envelope"):
        r._sp_probe_addresses()


from pathlib import Path

_FIB = str(Path(__file__).resolve().parent / "fixtures" / "ovp" / "fibonacci_riscv64.elf")

# -- RISC-V Zcmp ---------------------------------------------------------------
#
# GDB 13.1 (hfim-sim-qemu) prints cm.push {ra,s0},-32 (0xb856) as the
# compressed FP store with the same encoding.
_GDB_ZCMP = [
    (0x80000000, "add\tsp,sp,-16"),
    (0x80000002, "fsd\tfs5,48(sp)"),
    (0x80000004, "nop"),
]
_RV_D = "rv64i2p1_m2p0_a2p1_f2p2_d2p2_c2p0_zicsr2p0"


@pytest.mark.parametrize("isa,expected", [
    (None, [0x80000002, 0x80000004]),                  # ISA unknown: may be cm.push
    (_RV_D + "_zcmp1p0", [0x80000002, 0x80000004]),    # Zcmp: it is cm.push
    (_RV_D, [0x80000002]),                             # D, no Zcmp: a real FP store
])
def test_a_compressed_sp_fp_store_is_probed_unless_the_isa_rules_out_zcmp(isa, expected):
    assert sp_probe_addresses(_GDB_ZCMP, "riscv64", isa) == expected


def test_a_four_byte_fsd_is_never_a_push():
    insns = [(0x0, "fsd\tfs5,48(sp)"), (0x4, "nop"), (0x6, "nop")]
    assert sp_probe_addresses(insns, "riscv64", None) == []


def test_the_golden_reads_the_isa_of_its_elf():
    from fim.utils.sp_probes import program_patterns
    arch, isa, patterns = program_patterns(_FIB)
    assert arch == "riscv64" and isa.startswith("rv64i") and "_d2p2" in isa
    assert patterns is None                      # the first pattern set: key unchanged


def test_the_golden_probes_a_possible_push_of_an_elf_without_isa(tmp_path):
    elf = tmp_path / "noattr.elf"
    elf.write_bytes(open(_FIB, "rb").read()[:64])
    r = _arch_runner("riscv64", _GDB_ZCMP)
    r.elf_path = str(elf)
    assert r._sp_probe_addresses() == [0x80000002, 0x80000004]
