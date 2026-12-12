# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline tests: raw-bit FP register transport.

  - regnum map built from -data-list-register-names (mock), FP write
    emits the raw MI command shape, FP verify reads raw via the same
    list command, FLEN-not-XLEN guard (RV32+D does not truncate FP
    faults to 32 bits), and the integer-GPR path keeps its exact
    console command shapes.
  - subnormal round-trip logic at the unit level: hex-token encoding +
    union-string parsing for mantissa/exponent/sign flips of 0x0 and
    of a normal double, including gdb's zero-stripped print forms.
"""

import re

import pytest

from fim.core.gdb_controller import GDBController, GDBError


_FAKE_NAMES = (
    [f"x{i}" for i in range(32)] + ["pc"] +
    ["ft0", "ft1", "fs0", "fs1", "fa0", "fa1",
     "fa2", "fa3", "fa4", "fa5", "fa6", "fa7"]
)
_FA0 = _FAKE_NAMES.index("fa0")
_X5 = _FAKE_NAMES.index("x5")


class _RawTransportFake(GDBController):
    """MI-level fake: records every command; emulates register-names,
    raw write/list-value semantics for FP regs and console sets for GPRs."""

    def __init__(self, arch="riscv64", xlen=None):
        super().__init__(gdb_binary="fake-gdb", arch=arch, xlen=xlen)
        self._connected = True
        self.sent = []
        self.regs = {}          # regnum -> raw bits (FP path)
        self.gprs = {}          # name -> value (console path)

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        self.sent.append(command)
        if command == "-data-list-register-names":
            return [{"type": "result", "message": "done", "payload": {
                "register-names": list(_FAKE_NAMES)}}]
        if command.startswith("-data-write-register-values"):
            parts = command.split()
            # parts: [-data-write-register-values, x, regnum, "0xhex"]
            regnum = int(parts[-2])
            self.regs[regnum] = int(parts[-1].strip('"'), 16)
            return [{"type": "result", "message": "done", "payload": {}}]
        if command.startswith("-data-list-register-values"):
            regnum = int(command.split()[-1])
            bits = self.regs.get(regnum, 0)
            sign = "-" if bits >> 63 else ""
            shown = f"{bits & 0x7FFFFFFFFFFFFFFF:x}"
            value = ("{float = 0x%x, double = %s0x%s}"
                     % (bits & 0xFFFFFFFF, sign, shown))
            return [{"type": "result", "message": "done", "payload": {
                "register-values": [
                    {"number": str(regnum), "value": value}]}}]
        if "-data-evaluate-expression" in command:
            m = re.search(r"\$(\w+)", command)
            val = self.gprs.get(m.group(1), 0) if m else 0
            signed = val - (1 << 64) if val >> 63 else val
            return [{"type": "result", "message": "done",
                     "payload": {"value": str(signed)}}]
        m = re.search(r"set \$(\w+) = (-?\d+)\"?$", command)
        if m:
            self.gprs[m.group(1)] = int(m.group(2))
        return [{"type": "result", "message": "done", "payload": {}}]

    def fp_bits(self, name):
        return self.regs[self._regnum_maps[self._current_inferior][name]]


class TestRegnumMapFromRegisterNames:
    """Regnums come from -data-list-register-names, not constants."""

    def test_map_built_lazily_and_used(self):
        g = _RawTransportFake()
        assert g._regnum_maps == {}
        g.write_register("fa0", 0x3FF0000000000000)
        assert g._current_inferior in g._regnum_maps
        assert g._regnum_maps[
            g._current_inferior]["fa0"] == _FA0

    def test_absent_register_raises_descriptively(self):
        # An FPU-less cluster's target description carries no FP names:
        # simulate by pre-seeding inferior 1's map with GPRs only.
        g = _RawTransportFake()
        g._regnum_maps[1] = {"x5": 5, "pc": 32}
        with pytest.raises(GDBError, match="absent from"):
            g.read_register("fs2")   # real FP alias, not in the map


class TestFPWriteEmitsRawShape:
    """FP write carries full-width quoted hex on the raw MI form."""

    def test_write_command_shape(self):
        g = _RawTransportFake()
        v = 0x0000010000000000          # subnormal flip of 0.0
        g.write_register("fa0", v)
        expected = f'-data-write-register-values x {_FA0} "0x{v:016x}"'
        assert expected in g.sent
        assert g.fp_bits("fa0") == v

    def test_readback_uses_list_register_values(self):
        g = _RawTransportFake()
        g.write_register("fa0", 0xDEAD)
        assert any(c.startswith("-data-list-register-values x ")
                   for c in g.sent)

    def test_verify_bit_exact_on_subnormal(self):
        g = _RawTransportFake()
        v = 0x0000010000000000
        g.write_register("fa0", v)      # must NOT raise
        assert g.fp_bits("fa0") == v

    def test_flen_range_guard(self):
        g = _RawTransportFake()
        with pytest.raises(ValueError, match="64-bit"):
            g.write_register("fa0", 1 << 64)


class TestFLENNotXLEN:
    """A6d7 guard carried into 6f: an RV32+D config must not truncate FP
    faults to XLEN=32."""

    def test_rv32_xlen32_accepts_full_flen_write(self):
        g = _RawTransportFake(arch="riscv32", xlen=32)
        assert g._effective_arch_bits() == 32     # GPR view stays RV32
        v = 0x0000010000000000                    # needs all 64 FLEN bits
        g.write_register("fa0", v)                # no truncation, no raise
        assert g.fp_bits("fa0") == v

    def test_rv32_xlen32_still_clamps_gprs(self):
        g = _RawTransportFake(arch="riscv32", xlen=32)
        with pytest.raises(ValueError, match="32-bit"):
            g.write_register("x5", 1 << 32)


class TestGPRPathUnchanged:
    """The integer-GPR path keeps its exact console command shapes."""

    def test_gpr_write_emits_console_set(self):
        g = _RawTransportFake()
        g.write_register("x5", 0x1234, verify=False)
        expected = '-interpreter-exec console "set $x5 = 4660"'
        assert expected in g.sent
        assert not any(c.startswith("-data-write-register-values")
                       for c in g.sent)

    def test_gpr_read_emits_evaluate_expression(self):
        g = _RawTransportFake()
        g.gprs["x5"] = 0x1234
        assert g.read_register("x5") == 0x1234
        assert any("-data-evaluate-expression $x5" in c for c in g.sent)

    def test_gpr_sign_extension_verify_unchanged(self):
        # bit 63 set round-trips through the width-aware verify.
        g = _RawTransportFake()
        v = 0x8000000000000005
        g.write_register("x5", v)
        assert g.gprs["x5"] == v


class TestSubnormalRoundTripLogic:
    """Encode/parse helpers at the unit level."""

    FLIPS_OF_ZERO = [
        (0, 0x0000000000000001),          # mantissa LSB
        (40, 0x0000010000000000),         # the discriminating pattern
        (52, 0x0010000000000000),         # smallest normal boundary
        (63, 0x8000000000000000),         # sign bit
    ]

    @pytest.mark.parametrize("bit,expected", FLIPS_OF_ZERO)
    def test_flips_of_zero_encode_exactly(self, bit, expected):
        token = GDBController._fp_mi_hex(expected, 64)
        assert token == f'"0x{expected:016x}"'

    @pytest.mark.parametrize("bit,expected", FLIPS_OF_ZERO)
    def test_parser_roundtrips_flips_of_zero(self, bit, expected):
        # emulate gdb's zero-stripped print of the stored double member;
        # the sign bit surfaces as a '-' prefix.
        sign = "-" if expected >> 63 else ""
        printed = "{float = 0x0, double = %s0x%x}" % (
            sign, expected & 0x7FFFFFFFFFFFFFFF)
        assert GDBController._parse_fp_raw(printed) == expected

    def test_normal_double_roundtrip_with_zero_strip(self):
        bits = 0x400921fb54442d18                 # pi
        printed = "{float = 0x40490fdb, double = 0x400921fb54442d18}"
        assert GDBController._parse_fp_raw(printed) == bits

    def test_parser_rejects_unparseable(self):
        with pytest.raises(GDBError, match="Cannot parse raw FP value"):
            GDBController._parse_fp_raw("{float = 0x0, double = <junk>}")

    def test_flip_of_zero_not_flushed_to_zero(self):
        # A flip of 0x0 written as a double value comes back as 0x0
        # (flushed). The raw-bit helpers carry it losslessly end to end.
        old_flushed = 0x0
        intended = 0x0000010000000000
        token = GDBController._fp_mi_hex(intended, 64)
        parsed_back = GDBController._parse_fp_raw(
            "{float = 0x10000000000, double = 0x10000000000}")
        assert parsed_back == intended != old_flushed
        assert token.endswith('"')


_ABI_FP_NAMES = (
    [f"ft{i}" for i in range(8)] + ["fs0", "fs1"]
    + [f"fa{i}" for i in range(8)] + [f"fs{i}" for i in range(2, 12)]
    + [f"ft{i}" for i in range(8, 12)]
)


class _AbiNamedTarget(_RawTransportFake):
    """A target description that spells every FP register by its ABI
    name, in architectural order (f0..f31), as QEMU's RISC-V one does."""

    def _execute_command(self, command, timeout=None):
        if command == "-data-list-register-names":
            self.sent.append(command)
            return [{"type": "result", "message": "done", "payload": {
                "register-names": [f"x{i}" for i in range(32)] + ["pc"]
                + list(_ABI_FP_NAMES)}}]
        return super()._execute_command(command, timeout)


class TestRiscvFPAliases:
    """Every canonical fN resolves to the register its ABI name spells,
    and every ABI name to its own fN."""

    @pytest.mark.parametrize("n", range(32))
    def test_canonical_name_reaches_its_abi_register(self, n):
        g = _AbiNamedTarget()
        g.write_register(f"f{n}", 0x4000000000000000 + n)
        abi = _ABI_FP_NAMES[n]
        rmap = g._regnum_maps[g._current_inferior]
        assert rmap[f"f{n}"] == rmap[abi] == 33 + n
        assert g.regs[33 + n] == 0x4000000000000000 + n

    def test_alias_table_matches_the_campaign_alias_table(self):
        from fim.campaigns.register_campaign import ARCH_REGISTERS
        fp = {a: c for a, c in ARCH_REGISTERS["riscv64"]["aliases"].items()
              if c.startswith("f") and a != "fp"}
        assert dict(GDBController._FP_ALIAS_PAIRS) == fp
