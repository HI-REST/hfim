# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""stepi against QEMU, offline: the witness and the QEMU paths the
measurement rests on. Nothing here runs a simulator; the boot ROM's length,
the edge and the checkpoint rule are measured on the simulators."""
from fim.core.artifacts.hashing import elf_image_fingerprint
from fim.utils.elf_parser import ELFParser
from tests.ovp_support import FIX, ROOT

W = FIX / "siwitness"
ELF = W / "siwitness.elf"
IMAGE = "elf-image-v1:c95b364f38353a331c8fb0e8520b97318c5e3dbc5836229ff40967a8297c9b1b"


def test_witness():
    """The image the QEMU template builds; the entry at 0x80000000 and six
    li a0..a5 there (one 4-byte instruction each, distinct values); obs stores
    a0..a5, s1, s2 after them; nothing writes s1 or s2; a0 = 0 at 0x80000040;
    fim_init is one ret at 0x8000004c called from 0x80000044 (returning to
    0x80000048), fim_exit at 0x80000050."""
    assert elf_image_fingerprint(ELF) == IMAGE
    p = ELFParser(str(ELF))
    sym = {n: p.get_symbol_address(n) for n in ("_start", "after_seq", "after_init", "fim_init", "fim_exit")}
    assert sym == {"_start": 0x80000000, "after_seq": 0x80000018, "after_init": 0x80000048,
                   "fim_init": 0x8000004C, "fim_exit": 0x80000050}
    lst = (W / "siwitness.lst").read_text()
    for i, (reg, val) in enumerate((("a0", 17), ("a1", 34), ("a2", 51), ("a3", 68), ("a4", 85), ("a5", 102))):
        assert f"{0x80000000 + 4 * i:x}:" in lst and f"li\t{reg},{val}" in lst
    # no instruction of the program has s1 or s2 as its destination (a store's
    # first operand is its source, not a destination)
    dests = []
    for line in lst.splitlines():
        f = line.split("\t")
        if len(f) >= 4 and f[0].strip().startswith("8000"):
            mnem, ops = f[2].strip(), f[3]
            if not mnem.startswith("s") or mnem in ("sub", "subw", "sll", "slli", "srl", "srli", "sra", "srai", "slt", "sltu"):
                dests.append(ops.split(",")[0].strip())
    assert dests and "s1" not in dests and "s2" not in dests
    assert {"a0", "a1", "a2", "a3", "a4", "a5", "t3"} <= set(dests)
    assert "8000004c:\t00008067" in lst                      # fim_init: ret


def _program(lst):
    """The listing as {address: (mnemonic, operands)}."""
    out = {}
    for line in lst.splitlines():
        f = line.split("\t")
        if len(f) >= 3 and f[0].strip().startswith("8000"):
            ops = f[3].split("#")[0].strip() if len(f) >= 4 else ""
            out[int(f[0].strip().rstrip(":"), 16)] = (f[2].strip(), ops)
    return out


def test_exit_abi_is_zero_on_the_golden_path():
    """HFIM's rule: the golden exits with fim_exit's argument a0 = 0 (a
    witness that reaches fim_exit with a0 = 0x11 exits 17). Walking the golden path from the entry to fim_exit's first
    instruction (straight-line code, jal fim_init, its ret to after_init, jal
    fim_exit; no branch elsewhere), the last instruction that writes a0 is
    `li a0,0`, after the eight observable stores, and nothing after it writes
    a0 (fim_init's ret writes nothing)."""
    prog = _program((W / "siwitness.lst").read_text())
    pc, path, ra = 0x80000000, [], None
    for _ in range(64):
        if pc == 0x80000050:                       # fim_exit's first instruction: stop here
            break
        mnem, ops = prog[pc]
        path.append((pc, mnem, ops))
        if mnem == "jal":
            # objdump prints `jal ra,<t>` as `jal <t> <sym>` (ra implicit)
            ra, pc = pc + 4, int(ops.split(",")[-1].split()[0], 16)
        elif mnem == "ret":
            pc = ra
        else:
            assert not mnem.startswith("b") and mnem not in ("j", "jr", "jalr"), (hex(pc), mnem)
            pc += 4
    assert pc == 0x80000050
    writes = [(a, m, o) for a, m, o in path if not m.startswith("s") and o.split(",")[0] == "a0"]
    assert writes[-1] == (0x80000040, "li", "a0,0")
    stores = [a for a, m, o in path if m == "sd"]
    assert len(stores) == 8 and max(stores) < 0x80000040
    assert [a for a, m, o in path if a > 0x80000040 and o.split(",")[0] == "a0"] == []


def test_qemu_paths_the_measurement_rests_on():
    """QEMU as it is, read: stepi steps N times from where the run stands
    (no advance to fim_init before it); N <= 0 returns before the stop's
    record (no actual_pc, no marker_readback row); a checkpoint restore
    applies to stepi but not to icount (icount targets are absolute without a
    checkpoint); a missing legacy snapshot returns silently (the run stays
    cold: the control must tell the stops apart)."""
    bc = (ROOT / "fim" / "campaigns" / "base_campaign.py").read_text()
    loop = bc[bc.index("def _execute_to_injection_point_stepi"):]
    loop = loop[:loop.index("    def ", 10)]
    assert "for i in range(target_instruction):" in loop and "self.gdb.step_instruction()" in loop
    disp = bc[bc.index("    def _execute_to_injection_point(self"):]
    disp = disp[:disp.index("    def ", 10)]
    assert disp.index("if target_instruction <= 0:\n            return") < disp.index("_record_marker_readback")
    rest = bc[bc.index("    def _restore_checkpoint"):]
    rest = rest[:rest.index("    def ", 10)]
    assert "if not block_name and self.clock.injection_mode == 'icount':" in rest
    assert 'self.logger.debug(f"Checkpoint not found: {checkpoint_name}: {e}")\n            return' in rest
    start = bc[bc.index("    def _start_qemu_for_injection"):]
    start = start[:start.index("    def ", 10)]
    assert "relative_target = target_instruction" in start          # absolute without a checkpoint


def test_ovp_refusals_kept():
    """OVP keeps refusing timer and
    checkpoints; stepi is accepted only with an explicit faultlist, one hart and
    the declared reset (stepi_reset_steps, an integer >= 0): without it, with a
    bool or negative value, with several harts or with no faultlist (a seeded
    draw) it is refused."""
    from fim.core.ovp_plan import PlanRefused, check_config
    import pytest
    from tests.ovp_support import ovp_config
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp())
    with pytest.raises(PlanRefused, match="is not supported on OVP"):
        check_config(ovp_config(tmp, injection_mode="timer"))
    with pytest.raises(PlanRefused, match="takes no checkpoints"):
        check_config(ovp_config(tmp, checkpoint_locations=["fim_init"]))
    check_config(ovp_config(tmp, injection_mode="stepi", stepi_reset_steps=6))
    check_config(ovp_config(tmp, injection_mode="stepi", stepi_reset_steps=0))
    for over, why in (({}, "needs stepi_reset_steps"), ({"stepi_reset_steps": True}, "needs stepi_reset_steps"),
                      ({"stepi_reset_steps": -1}, "needs stepi_reset_steps"),
                      ({"stepi_reset_steps": 6.0}, "needs stepi_reset_steps"),
                      ({"stepi_reset_steps": 6, "num_cores": 2}, "stepi with num_cores > 1"),
                      ({"stepi_reset_steps": 6, "faultlist_csv": None}, "seeded stepi draw")):
        cfg = {k: v for k, v in ovp_config(tmp, injection_mode="stepi", **over).items() if v is not None}
        with pytest.raises(PlanRefused, match=why):
            check_config(cfg)
    with pytest.raises(PlanRefused, match="takes no checkpoints"):
        check_config(ovp_config(tmp, injection_mode="stepi", stepi_reset_steps=6,
                                checkpoint_locations=["fim_init"]))
    # the field only with stepi: refused in icount (explicit or by default) and breakpoint
    for mode in ("icount", "breakpoint", None):
        cfg = {k: v for k, v in ovp_config(tmp, injection_mode=mode, stepi_reset_steps=6).items()
               if v is not None}
        with pytest.raises(PlanRefused, match="stepi_reset_steps: declared with injection_mode"):
            check_config(cfg)
    check_config(ovp_config(tmp, injection_mode="icount"))        # icount without it unchanged


def _stepi_controller(tmp_path, monkeypatch, reset_steps):
    from tests.ovp_support import install_package, new_controller, ovp_config
    install_package(tmp_path, monkeypatch, {})
    cfg = ovp_config(tmp_path, elf=ELF, injection_mode="stepi", stepi_reset_steps=reset_steps,
                     rows=((1, reset_steps + 1, "a0", 8),),
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "obs", "type": "uint64_t[8]"}]})
    c = new_controller(cfg)
    c.set_instruction_budget(4000)
    return c


def test_stepi_maps_to_the_coordinate_of_the_declared_reset(tmp_path, monkeypatch):
    """N single steps from a reset declared stepi_reset_steps
    steps before the ELF entry is the coordinate c = N - R + 1 the driver is
    staged with (c - 1 retired from the entry): R 6 (QEMU's profile):
    N 6 -> 1, 7 -> 2, 12 -> 7; R 0 (the entry): N 0 -> 1, 1 -> 2, 6 -> 7."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.core.ovp_plan import stepi_coordinate
    for r, pairs in ((6, ((6, 1), (7, 2), (8, 3), (12, 7))), (0, ((0, 1), (1, 2), (2, 3), (6, 7)))):
        assert [stepi_coordinate(n, r) for n, _ in pairs] == [c for _, c in pairs]
        c = _stepi_controller(tmp_path / f"r{r}", monkeypatch, r)
        for n, want in pairs:
            c.prepare_injection(FaultSpec(index=0, instruction_count=n, target_type="register",
                                          target_name="a0", bit_position=8))
            c.inject_register_fault("a0", 1 << 8, instruction_count=n)
            assert c._pending["coord"] == want


def test_stepi_rows_outside_the_profile_refused():
    """A stepi row with N < stepi_reset_steps lies inside the reference
    reset's steps before the entry (QEMU's boot ROM on its profile) and has no
    OVP instant: the replay check refuses it, naming the row; N = R (the entry)
    and beyond are accepted; a breakpoint column on a stepi row is refused."""
    import pytest
    from fim.campaigns.base_campaign import FaultSpec
    from fim.core.ovp_plan import PlanRefused, check_replay

    def rows(*ns):
        return [FaultSpec(index=i, instruction_count=n, target_type="register",
                          target_name="a0", bit_position=8) for i, n in enumerate(ns)]
    assert check_replay(rows(6, 7, 12), mode="stepi", reset_steps=6) == ["x10", "x10", "x10"]
    assert check_replay(rows(0, 1), mode="stepi", reset_steps=0) == ["x10", "x10"]
    with pytest.raises(PlanRefused, match=r"row 2: stepi 5 is inside the reference reset's 6 steps"):
        check_replay(rows(6, 5), mode="stepi", reset_steps=6)
    bad = rows(7)
    bad[0].hit_instance = 1
    with pytest.raises(PlanRefused, match="hit_instance is a breakpoint-mode column"):
        check_replay(bad, mode="stepi", reset_steps=6)


def test_stepi_reset_steps_read_only_in_stepi(tmp_path, monkeypatch):
    """The controller reads stepi_reset_steps only in stepi mode; in
    icount (where check_config refuses the field) it neither converts it nor
    shifts the coordinate: a malformed value cannot reach int() outside stepi,
    and an icount row stages its own count."""
    import inspect
    from fim.campaigns.base_campaign import FaultSpec
    from fim.core import ovp_simulator
    src = inspect.getsource(ovp_simulator)
    assert "int(self._view.stepi_reset_steps" not in src
    from tests.ovp_support import install_package, new_controller, ovp_config
    install_package(tmp_path, monkeypatch, {})
    cfg = ovp_config(tmp_path, elf=ELF, injection_mode="icount", rows=((1, 3, "a0", 8),),
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "obs", "type": "uint64_t[8]"}]})
    c = new_controller(cfg)
    c.set_instruction_budget(4000)
    import dataclasses                       # as if it bypassed check_config: never read
    c._view = dataclasses.replace(c._view, stepi_reset_steps="x")
    rows = [FaultSpec(index=0, instruction_count=3, target_type="register", target_name="a0",
                      bit_position=8)]
    assert c.check_replay(rows) == ["x10"]
    c.prepare_injection(rows[0])
    c.inject_register_fault("a0", 1 << 8, instruction_count=3)
    assert c._pending["coord"] == 3


def test_qemu_stepi_unchanged():
    """QEMU is the reference: QEMU's stepi path reads no stepi_reset_steps
    (the stepping loop and the restore are unchanged), and a QEMU
    stepi campaign without it validates."""
    import tempfile
    from pathlib import Path
    from fim.utils.config import load_config, validate_config
    for f in ("fim/campaigns/base_campaign.py", "fim/campaigns/register_campaign.py",
              "fim/campaigns/memory_campaign.py", "fim/core/qemu_controller.py",
              "fim/campaigns/injection_point_selector.py"):
        assert "stepi_reset_steps" not in (ROOT / f).read_text()
    q = Path(tempfile.mkdtemp()) / "q.yaml"
    q.write_text("benchmark: siwitness\nseed: 1\nnum_injections: 1\ninjection_mode: stepi\n"
                 "target_types: [register]\ntarget_registers: [a0]\nfault_model: single_bit_flip\n"
                 "timeout: 30\nsimulator_backend: qemu\n")
    validate_config(load_config(str(q)))
