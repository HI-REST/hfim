# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline gates: U54 FLOATING-POINT register injection path.

FP registers move raw FLEN-wide bits through
-data-write-register-values / -data-list-register-values, not through the
float-literal transport (`set $fa5 = (double)<val>` + `(unsigned long long)$fa5`
cast), whose float-conversion layer flushes SUBNORMAL writes to zero.
Reads return full 64 bits, arbitrary flips round-trip, and the path
composes with select_hart(cluster=1).

What these assert offline:

  * read_register on an f-reg emits `-data-list-register-values x <regnum>`
    and returns the raw 64-bit pattern parsed from the target's union view.
  * write_register on an f-reg emits
    `-data-write-register-values x <regnum> "0x<16hex>"` carrying the exact
    IEEE-754 bit pattern (mantissa OR exponent flip round-trips).
  * this path works AFTER select_hart(hart, cluster=1) - the U54 attach and
    the FP path share one controller with no interference.
"""

import struct

from fim.core.gdb_controller import GDBController
from fim.core.fault_models import SingleBitFlip
from fim.utils.prng import SeededPRNG


# Canonical riscv-FP name table slice the fake target description exposes
# (ABI aliases; regnums are the MAP's business, never hardcoded in fim).
_FAKE_NAMES = (
    [f"x{i}" for i in range(32)] +
    ["ft0", "ft1", "fs0", "fs1", "fa0", "fa1",
     "fa2", "fa3", "fa4", "fa5", "fa6", "fa7"]
)
_FA0 = _FAKE_NAMES.index("fa0")
_FA5 = _FAKE_NAMES.index("fa5")


class _FakeRawFloatGdb(GDBController):
    """Fake target that speaks the raw MI dialect.

    Stores FP registers as raw 64-bit patterns keyed by regnum. Emulates
    gdb's union x-format printing ({float = 0x.., double = 0x..} with
    leading zeros stripped). Captures every emitted command.
    """

    def __init__(self, initial_fa5_bits=0):
        super().__init__(gdb_binary="fake-gdb", arch="riscv64")
        self._connected = True
        self.sent = []
        self.regs = {_FA5: initial_fa5_bits & 0xFFFFFFFFFFFFFFFF}
        # pre-populate the regnum map the way a post-attach fetch would;
        # a fetch via -data-list-register-names must NOT change numbering.
        self._regnum_maps[2] = {n.lower(): i for i, n in enumerate(_FAKE_NAMES)}

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        self.sent.append(command)
        if command == "-data-list-register-names":
            return [{"type": "result", "message": "done", "payload": {
                "register-names": list(_FAKE_NAMES)}}]
        if command.startswith("-data-write-register-values"):
            parts = command.split()
            regnum = int(parts[-2])
            hexval = parts[-1].strip('"')
            self.regs[regnum] = int(hexval, 16)
            return [{"type": "result", "message": "done", "payload": {}}]
        if command.startswith("-data-list-register-values"):
            regnum = int(command.split()[-1])
            bits = self.regs.get(regnum, 0)
            value = "{float = 0x%x, double = 0x%x}" % (
                bits & 0xFFFFFFFF, bits)
            return [{"type": "result", "message": "done", "payload": {
                "register-values": [
                    {"number": str(regnum), "value": value}]}}]
        if "-data-evaluate-expression" in command:
            m = None
            import re
            m = re.search(r"\$(\w+)", command)
            if m:
                num = self._regnum_maps[2].get(m.group(1))
                if num is not None and num in self.regs:
                    return [{"type": "result", "message": "done",
                             "payload": {"value": str(self.regs[num])}}]
            return [{"type": "result", "message": "done",
                     "payload": {"value": "0"}}]
        return [{"type": "result", "message": "done", "payload": {}}]

    def bits(self):
        return self.regs[_FA5]


# A live double from the U54 payload (fa5 after its x=x*k+c loop): 1108.174...
_FA5_BITS = 0x409150B24B5B10D6


class TestFloatRawReadPath:
    """read_register on an f-reg uses -data-list-register-values x <regnum>
    and returns the raw 64-bit bit pattern."""

    def test_read_emits_raw_list_command(self):
        g = _FakeRawFloatGdb(_FA5_BITS)
        val = g.read_register("fa5")
        assert val == _FA5_BITS
        assert any(c.startswith("-data-list-register-values x ")
                   for c in g.sent)
        assert all("(double)" not in c for c in g.sent)

    def test_read_returns_full_64_bits(self):
        # -inf bit pattern must NOT be truncated or sign-mangled.
        g = _FakeRawFloatGdb(0xFFF0000000000000)
        assert g.read_register("fa5") == 0xFFF0000000000000


class TestFloatRawWritePath:
    """write_register on an f-reg emits the quoted raw-hex token with the
    exact IEEE-754 bit pattern, so an arbitrary bit-flip round-trips."""

    def test_mantissa_flip_roundtrips(self):
        g = _FakeRawFloatGdb(_FA5_BITS)
        faulty, bit = SingleBitFlip(prng=SeededPRNG(seed=60201)).inject(
            _FA5_BITS, bit_width=64, bit_position=3)
        g.write_register("fa5", faulty)          # verify=True reads back
        assert g.bits() == faulty
        assert bin(_FA5_BITS ^ faulty).count("1") == 1
        expected_cmd = ('-data-write-register-values x '
                        f'{_FA5} "0x{faulty:016x}"')
        assert expected_cmd in g.sent

    def test_exponent_flip_roundtrips_and_halves(self):
        g = _FakeRawFloatGdb(_FA5_BITS)
        faulty, ebit = SingleBitFlip(prng=SeededPRNG(seed=1)).inject(
            _FA5_BITS, bit_width=64, bit_position=52)  # lowest exponent bit
        g.write_register("fa5", faulty)
        assert g.bits() == faulty
        v0 = struct.unpack("d", struct.pack("Q", _FA5_BITS))[0]
        v1 = struct.unpack("d", struct.pack("Q", faulty))[0]
        # flipping the low exponent bit of this value exactly halves it.
        assert abs((v1 / v0) - 0.5) < 1e-9


class TestFloatPathComposesWithU54Cluster:
    """The raw FP path works AFTER select_hart(cluster=1): the U54
    attach and the FP path share one controller."""

    def test_fp_read_after_u54_cluster_attach(self):
        g = _FakeRawFloatGdb(_FA5_BITS)
        g.select_hart(0, cluster=1)
        assert '-interpreter-exec console "attach 2"' in g.sent
        assert '-interpreter-exec console "thread 2.1"' in g.sent
        assert g._attached_inferiors == {1, 2}
        assert g.read_register("fa5") == _FA5_BITS

    def test_fp_flip_after_u54_cluster_attach(self):
        g = _FakeRawFloatGdb(_FA5_BITS)
        g.select_hart(3, cluster=1)  # 4th U54 -> thread 2.4
        assert '-interpreter-exec console "thread 2.4"' in g.sent
        before = g.read_register("fa5")
        faulty, _ = SingleBitFlip(prng=SeededPRNG(seed=7)).inject(
            before, bit_width=64, bit_position=52)
        g.write_register("fa5", faulty)
        after = g.read_register("fa5")
        assert after == faulty
        assert bin(before ^ after).count("1") == 1
        # a second FP select in the same cluster must NOT re-attach.
        g.sent.clear()
        g.select_hart(2, cluster=1)
        assert all("attach" not in c for c in g.sent)
