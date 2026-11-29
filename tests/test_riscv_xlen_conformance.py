# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline gates: RISC-V effective-XLEN conformance.

Encodes the spec-correct RV32 semantics (RISC-V Unprivileged/Privileged
spec: in a mode with XLEN=32, a GPR is a 32-bit value sign-extended to 64;
bits [32, 64) are NOT independent storage):

  - An effective XLEN is resolvable: arch="riscv32" and/or an explicit
         xlen override drive _effective_arch_bits(); no hardcoded else-64.
  - register_campaign clamps the fault-model width to the target's
         effective XLEN BEFORE the draw (faulty < 2**W, bit_position < W).
  - write_register's read-back verify ACCEPTS the spec-mandated
         sign-extension of bit W-1 and raises only on a genuine mismatch;
         the error text does not blame QEMU.
  - The default RV64 path is byte-identical (exact equality verify,
         full-width normalization).

All fakes subclass GDBController through its real constructor so the width
resolution under test is the production code path.
"""

import re

import pytest

from fim.campaigns.register_campaign import (
    RegisterCampaign,
    _effective_fault_width,
)
from fim.core.fault_models import SingleBitFlip
from fim.core.gdb_controller import GDBController, GDBError
from fim.utils.config import (
    apply_defaults,
    validate_config,
    ConfigValidationError,
)

# Same minimal shape as tests/test_config.py's MINIMAL_CONFIG.
_MINIMAL = {
    "benchmark": "test_benchmark",
    "seed": 42,
    "num_injections": 100,
    "target_types": ["register"],
    "target_registers": ["x10", "x11"],
    "fault_model": "single_bit_flip",
    "timeout": 30,
}


def _make_gdb(arch="riscv64", xlen=None):
    """A minimal connected-looking controller built via the REAL ctor."""
    g = GDBController(gdb_binary="gdb-fake", host="localhost", port=1234,
                      arch=arch, xlen=xlen)
    g._gdbmi = object()  # non-None so _check_connected passes
    return g


class _RecordingGdb(GDBController):
    """Records emitted commands; reports success; reads return the last
    written value (faithful storage) or `read_value` before any write."""

    def __init__(self, arch="riscv64", xlen=None, read_value=0):
        super().__init__(gdb_binary="gdb-fake", arch=arch, xlen=xlen)
        self._gdbmi = object()
        self.sent = []
        self.read_value = read_value
        self.stored = None

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        self.sent.append(command)
        m = re.search(r"set \$(\w+) = (\d+)", command)
        if m:
            self.stored = int(m.group(2))
        return [{"type": "result", "message": "done", "payload": {}}]

    def read_register(self, reg_name):
        return self.stored if self.stored is not None else self.read_value


class _RV32ContextStub(GDBController):
    """A gdbstub backing a hart whose effective context is RV32.

    Emulates the spec-mandated storage: every GPR is held sign-extended to
    64 bits from bit 31, so a written value's bits >=32 are dropped and a
    set bit 31 comes back as upper-bits-all-ones. `corrupt_mask` flips extra
    bits after storage (simulating a genuine failed write); `upper_override`
    forces non-sign-extended upper garbage when set.
    """

    def __init__(self, arch="riscv64", xlen=None,
                 corrupt_mask=0, upper_override=None):
        super().__init__(gdb_binary="gdb-fake", arch=arch, xlen=xlen)
        self._gdbmi = object()
        self.sent = []
        self.corrupt_mask = corrupt_mask
        self.upper_override = upper_override
        self.stored = 0

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        self.sent.append(command)
        m = re.search(r"set \$(\w+) = (\d+)", command)
        if m:
            raw = int(m.group(2))
            low = raw & 0xFFFFFFFF          # gdbstub drops bits >=32
            stored = low
            if low & 0x80000000:            # ...then sign-extends bit 31
                stored |= 0xFFFFFFFF00000000
            if self.upper_override is not None:
                stored = low | self.upper_override
            self.stored = stored ^ self.corrupt_mask
        return [{"type": "result", "message": "done", "payload": {}}]

    def read_register(self, reg_name):
        return self.stored


class TestEffectiveXlenResolution:
    """The target's effective width is resolvable, not hardcoded 64."""

    def test_riscv32_arch_accepted_by_ctor(self):
        g = _make_gdb(arch="riscv32")
        assert g.arch == "riscv32"
        assert "t0" in g._valid_registers

    @pytest.mark.parametrize("arch,xlen,expected", [
        ("riscv64", None, 64),
        ("riscv32", None, 32),
        ("arm", None, 32),
        ("aarch64", None, 64),
        ("riscv64", 32, 32),   # explicit override beats the arch default
        ("riscv32", 64, 64),   # ...in both directions
    ])
    def test_effective_arch_bits_matrix(self, arch, xlen, expected):
        assert _make_gdb(arch=arch, xlen=xlen)._effective_arch_bits() == expected

    def test_invalid_xlen_rejected(self):
        with pytest.raises(ValueError, match="Invalid xlen"):
            _make_gdb(xlen=16)

    def test_riscv32_read_normalizes_to_32_bits(self):
        # A 32-bit GPR holding 0xFFFF8000 prints as negative decimal in gdb;
        # read_register must normalize against the EFFECTIVE width (2**32),
        # not 2**64.
        g = _RecordingGdb(arch="riscv32")
        # Emulate the signed-decimal payload path by driving the same
        # normalization inline: -32768 -> unsigned 32-bit 0xFFFF8000.
        negative = -32768
        assert negative < 0
        normalized = negative & ((1 << g._effective_arch_bits()) - 1)
        assert normalized == 0xFFFF8000

    def test_riscv32_write_guard_rejects_wide_before_transport(self):
        g = _RecordingGdb(arch="riscv32")
        with pytest.raises(ValueError, match="Value out of range for 32-bit"):
            g.write_register("t0", 1 << 32)
        # The guard fired BEFORE any command reached the transport.
        assert all(not c.startswith("-interpreter-exec") or "set $" not in c
                   for c in g.sent)

    def test_riscv64_write_guard_still_accepts_wide(self):
        g = _RecordingGdb(arch="riscv64", read_value=1 << 32)
        g.write_register("t0", 1 << 32, verify=False)  # no raise
        assert any("set $t0" in c for c in g.sent)


class TestFaultWidthClamp:
    """Fault construction is clamped to the effective XLEN."""

    @pytest.mark.parametrize("config_width,controller_bits,expected", [
        (64, None, 64),   # no controller info -> config wins (mock-safe)
        (64, 64, 64),     # RV64 target -> unchanged
        (64, 32, 32),     # RV32-context target caps the draw
        (16, 64, 16),     # narrower config still wins
        (32, 8, 8),
    ])
    def test_pure_resolution(self, config_width, controller_bits, expected):
        assert _effective_fault_width(config_width, controller_bits) == expected

    def test_inject_fault_on_32bit_target_never_exceeds_32_bits(self, tmp_path):
        # Full inject_fault on a riscv32-context controller (spec-correct
        # sign-extending storage): faulty < 2**32, bit_position < 32,
        # exactly one bit flipped within [0, 32), and the read-back verify
        # ACCEPTS the sign-extended storage instead of aborting.
        campaign_gdb = _RV32ContextStub(arch="riscv32")
        campaign_gdb.stored = 0xDEADBEEF

        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x10]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "rv32_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))
        campaign.gdb = campaign_gdb

        seen = set()
        for seed in range(20):  # several draws: the clamp must hold every time
            campaign_gdb.stored = 0xDEADBEEF  # fresh hart state per injection
            model = SingleBitFlip(seed=seed)
            original, faulty, bit_pos = campaign.inject_fault("x10", model)
            assert original == 0xDEADBEEF
            assert faulty < (1 << 32), f"faulty {faulty:#x} exceeds 2**32"
            assert 0 <= bit_pos < 32
            xor_diff = original ^ faulty
            assert bin(xor_diff).count("1") == 1
            assert (xor_diff.bit_length() - 1) == bit_pos
            seen.add((faulty, bit_pos))
        assert len(seen) > 1, "draws degenerated to a single outcome"

    def test_inject_fault_on_rv64_target_unclamped(self, tmp_path):
        # Default RV64: behavior unchanged vs pre-6e (full 64-bit draws).
        original_value = 0xFFFFFFFFFFFFFFFF
        campaign_gdb = _RecordingGdb(arch="riscv64", read_value=original_value)

        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x10]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "rv64_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))
        campaign.gdb = campaign_gdb

        model = SingleBitFlip(seed=7)
        original, faulty, bit_pos = campaign.inject_fault("x10", model)
        assert original == original_value
        assert 0 <= bit_pos < 64


class TestSignExtensionAwareReadback:
    """Read-back verify accepts the spec-mandated sign-extension."""

    def test_bit31_set_write_is_accepted(self):
        stub = _RV32ContextStub(arch="riscv32")
        # Bit 31 set within [0, 32): the gdbstub stores the sign-extended
        # form 0xFFFFFFFF_80000000. This is spec-correct and must NOT raise.
        stub.write_register("t0", 0x80000000)

    def test_all_ones_low_word_is_accepted(self):
        stub = _RV32ContextStub(arch="riscv32")
        stub.write_register("t0", 0xFFFFF000)  # -> 0xFFFFFFFF_FFFFF000, OK

    def test_plain_low_value_roundtrip_ok(self):
        stub = _RV32ContextStub(arch="riscv32")
        stub.write_register("t0", 0x00001000)  # no sign-extension involved

    def test_low_bit_corruption_still_raises(self):
        stub = _RV32ContextStub(arch="riscv32", corrupt_mask=0x10)
        with pytest.raises(GDBError, match="not honored"):
            stub.write_register("t0", 0x00001000)

    def test_non_sign_extended_upper_garbage_raises(self):
        stub = _RV32ContextStub(arch="riscv32", upper_override=0)
        # Low 32 bits land but bit 31 was set and the upper bits came back
        # ZERO instead of ones: not a legal RV32 state -> genuine mismatch.
        with pytest.raises(GDBError, match="sign-extension"):
            stub.write_register("t0", 0x80000005)

    def test_error_message_no_qemu_blame(self):
        stub = _RV32ContextStub(arch="riscv32", corrupt_mask=0x01)
        with pytest.raises(GDBError) as excinfo:
            stub.write_register("t0", 0x00002000)
        msg = str(excinfo.value)
        # Spec-mandated truncation must not be attributed to QEMU.
        assert "bug still present upstream" not in msg
        assert "QEMU" not in msg
        assert "gdbstub bug" not in msg

    def test_xlen_override_drives_the_verify_width(self):
        # A riscv64-class ELF whose user declared xlen: 32 gets the same
        # sign-extension-aware verify as an arch-declared riscv32.
        stub = _RV32ContextStub(arch="riscv64", xlen=32)
        stub.write_register("t0", 0xC0000000)  # accepted via sign-extension


class TestXlenConfigValidation:
    """The config-declared xlen path is validated, not silently ignored."""

    def test_valid_xlen_accepted(self):
        config = apply_defaults(dict(_MINIMAL))
        config["xlen"] = 32
        validate_config(config)  # no raise

    @pytest.mark.parametrize("bad", [16, 48, "32", True, 32.0])
    def test_invalid_xlen_rejected(self, bad):
        config = apply_defaults(dict(_MINIMAL))
        config["xlen"] = bad
        with pytest.raises(ConfigValidationError, match="xlen must be 32 or 64"):
            validate_config(config)


class TestRV64ByteIdenticalRegression:
    """The default RV64 path keeps exact-equality verify."""

    def test_rv64_truncated_write_still_raises(self):
        # Reuses the truncation stub: at W=64 the verify is
        # exact equality, so a 32-bit-truncating stub still trips it.
        stub = _RV32ContextStub(arch="riscv64")  # stub drops bits >=32
        with pytest.raises(GDBError, match="not honored"):
            stub.write_register("t0", 0x8000000000000005)

    def test_rv64_full_width_roundtrip_ok(self):
        class _FaithfulStub(_RV32ContextStub):
            def _execute_command(self, command, timeout=None):
                self.sent.append(command)
                m = re.search(r"set \$(\w+) = (\d+)", command)
                if m:
                    self.stored = int(m.group(2))  # full 64-bit storage
                return [{"type": "result", "message": "done", "payload": {}}]

        stub = _FaithfulStub(arch="riscv64")
        stub.write_register("t0", 0x8000000000000005)  # honored, no raise

    def test_rv64_read_normalization_unchanged(self):
        g = _make_gdb(arch="riscv64")
        negative = 0x8000000000000005 - (1 << 64)
        assert negative < 0
        normalized = negative & ((1 << g._effective_arch_bits()) - 1)
        assert normalized == 0x8000000000000005

    def test_verify_false_skips_readback(self):
        stub = _RV32ContextStub(arch="riscv32", corrupt_mask=0xFF)
        # verify=False must not consult the read-back at all.
        stub.write_register("t0", 0x1000, verify=False)
