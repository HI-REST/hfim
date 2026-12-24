# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for RegisterCampaign class.

Tests register fault injection campaign implementation including:
- Configuration validation
- Register target selection
- Fault injection mechanics
- PRNG reproducibility
"""

import os
import pytest
from unittest.mock import Mock, patch, MagicMock

from fim.campaigns.register_campaign import (
    RegisterCampaign,
    VALID_REGISTERS,
    REGISTER_ALIASES,
    extract_used_registers,
    _objdump_path_from_profile,
)
from fim.campaigns.base_campaign import (
    CampaignSetupError,
    CampaignExecutionError,
)
from fim.core.fault_models import SingleBitFlip
from fim.core.gdb_controller import GDBError
from fim.utils.prng import SeededPRNG


@pytest.fixture
def test_config_path(tmp_path):
    """Create temporary config file for testing."""
    config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x10, x11, x12]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
bit_width: 64
"""
    config_path = tmp_path / "test_config.yaml"
    config_path.write_text(config)

    # Create dummy ELF file to pass path validation
    build_dir = tmp_path / "build" / "test_benchmark"
    build_dir.mkdir(parents=True)
    elf_path = build_dir / "test_benchmark.elf"
    elf_path.write_bytes(b"\x7fELF")  # Minimal ELF magic number

    return str(config_path)


@pytest.fixture
def config_with_aliases(tmp_path):
    """Create config with register aliases."""
    config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [ra, sp, a0, t0, s0]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
    config_path = tmp_path / "alias_config.yaml"
    config_path.write_text(config)

    build_dir = tmp_path / "build" / "test_benchmark"
    build_dir.mkdir(parents=True)
    elf_path = build_dir / "test_benchmark.elf"
    elf_path.write_bytes(b"\x7fELF")

    return str(config_path)


class TestRegisterCampaignInitialization:
    """Test RegisterCampaign initialization and configuration validation."""

    def test_init_success(self, test_config_path):
        """Test successful initialization with valid config."""
        campaign = RegisterCampaign(test_config_path)

        assert campaign.config['benchmark'] == 'test_benchmark'
        assert campaign.config['seed'] == 42
        assert len(campaign._target_registers) == 3
        assert 'x10' in campaign._target_registers
        assert 'x11' in campaign._target_registers
        assert 'x12' in campaign._target_registers

    def test_init_with_aliases(self, config_with_aliases):
        """Test initialization with register aliases."""
        campaign = RegisterCampaign(config_with_aliases)

        # Aliases should be converted to canonical names
        assert 'x1' in campaign._target_registers  # ra -> x1
        assert 'x2' in campaign._target_registers  # sp -> x2
        assert 'x10' in campaign._target_registers  # a0 -> x10
        assert 'x5' in campaign._target_registers  # t0 -> x5
        assert 'x8' in campaign._target_registers  # s0 -> x8

    def test_init_pc_explicit(self, tmp_path):
        """pc is a special (non-GPR) register; explicit listing is accepted."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [a1, pc, t0]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "pc_explicit.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))
        # a1 -> x11, t0 -> x5, pc stays canonical 'pc' (not a GPR alias)
        assert 'pc' in campaign._target_registers
        assert 'x11' in campaign._target_registers
        assert 'x5' in campaign._target_registers

    def test_init_auto_directive_unions_extras(self, tmp_path):
        """auto_registers: true builds the autodetected pool and unions extras."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
auto_registers: true
target_registers: [pc]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "auto_extras.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        with patch.object(
            RegisterCampaign, "_autodetect_registers",
            return_value=["a0", "a1", "t0"],
        ):
            campaign = RegisterCampaign(str(config_path))
            # auto waits for the ELF (setup); resolve it here
            _ = campaign._target_registers
        # autodetected pool plus the explicit pc extra
        assert 'x10' in campaign._target_registers   # a0
        assert 'x11' in campaign._target_registers   # a1
        assert 'x5' in campaign._target_registers    # t0
        assert 'pc' in campaign._target_registers

    def test_init_auto_directive_pool_only(self, tmp_path):
        """auto_registers: true with no target_registers uses the pool alone."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
auto_registers: true
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "auto_only.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        with patch.object(
            RegisterCampaign, "_autodetect_registers",
            return_value=["a0", "t0"],
        ):
            campaign = RegisterCampaign(str(config_path))
            assert set(campaign._target_registers) == {"x10", "x5"}

    def test_init_legacy_auto_string_still_works(self, tmp_path):
        """The string form target_registers: auto still autodetects."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: auto
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "legacy_auto.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # target_registers: auto disassembles the ELF, which needs the
        # elf_path setup() resolves, so the register set is resolved on
        # first use rather than in __init__. The patch has to stay in
        # place across that access.
        with patch.object(
            RegisterCampaign, "_autodetect_registers",
            return_value=["a0", "a1"],
        ):
            campaign = RegisterCampaign(str(config_path))
            assert set(campaign._target_registers) == {"x10", "x11"}

    def test_init_no_target_registers(self, tmp_path):
        """Test initialization fails without target_registers."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "no_targets.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # Config validation catches this before RegisterCampaign can
        with pytest.raises(CampaignSetupError, match="target_registers is required"):
            RegisterCampaign(str(config_path))

    def test_init_invalid_register_type(self, tmp_path):
        """A scalar target_registers other than 'auto' is rejected."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: x10
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "invalid_type.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # The only valid string form is 'auto'; any other scalar is rejected.
        with pytest.raises(CampaignSetupError, match="must be 'auto'"):
            RegisterCampaign(str(config_path))

    def test_init_invalid_register_name(self, tmp_path):
        """Test initialization fails with invalid register name."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x10, invalid_reg, x11]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "invalid_reg.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        with pytest.raises(CampaignSetupError, match="Invalid register"):
            RegisterCampaign(str(config_path))

    def test_init_x0_register_rejected(self, tmp_path):
        """Test that x0/zero register is rejected."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x0, x10]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "x0_reg.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        with pytest.raises(CampaignSetupError, match="Cannot target x0"):
            RegisterCampaign(str(config_path))

    def test_init_duplicate_registers_removed(self, tmp_path):
        """Test that duplicate register names are removed."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
target_registers: [x10, x11, x10, ra, x1]
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "duplicates.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))

        # Should have 3 unique registers: x10, x11, x1 (ra=x1 is duplicate)
        assert len(campaign._target_registers) == 3
        assert 'x10' in campaign._target_registers
        assert 'x11' in campaign._target_registers
        assert 'x1' in campaign._target_registers


# Canned objdump -d output: a small RISC-V routine touching computation int
# registers (a0/a1/t0/s0), float registers (fa0/fs1/ft2), AND control/pointer
# GPRs (ra/sp/gp). The GPR regex now picks up the control registers too -- the
# whole register file is fair game for autodetect.
_FAKE_OBJDUMP = """
00000000800000b0 <main>:
    800000b0:\taddi\tsp,sp,-32
    800000b4:\tsd\tra,24(sp)
    800000b8:\tli\ta0,5
    800000bc:\tmv\ta1,a0
    800000c0:\tadd\tt0,a0,a1
    800000c4:\tmv\ts0,t0
    800000c8:\tauipc\tgp,0x2
    800000cc:\tfadd.d\tfa0,fa0,fs1
    800000d0:\tfmv.d\tft2,fa0
    800000d4:\tret
"""


class TestRegisterAutodetect:
    """target_registers: auto - SOFIA-parity ELF register extraction."""

    def test_objdump_derived_from_gdb_path(self):
        prof = {"gdb_path": "/x/bin/riscv64-unknown-linux-gnu-gdb"}
        assert _objdump_path_from_profile(prof) == \
            "/x/bin/riscv64-unknown-linux-gnu-objdump"

    def test_objdump_explicit_override_wins(self):
        prof = {"gdb_path": "/x/gdb", "objdump_path": "/custom/objdump"}
        assert _objdump_path_from_profile(prof) == "/custom/objdump"

    def test_objdump_none_without_gdb(self):
        assert _objdump_path_from_profile({}) is None

    def _run(self, include_int, include_floats):
        completed = Mock(stdout=_FAKE_OBJDUMP, stderr="")
        with patch("fim.campaigns.register_campaign.subprocess.run",
                   return_value=completed):
            return extract_used_registers(
                "fake.elf", "/fake/objdump",
                include_int=include_int, include_floats=include_floats,
            )

    def test_extracts_used_int_gprs(self):
        # GPR regex covers the whole integer register file: computation
        # registers (a0/a1/t0/s0) AND control/pointer registers (ra/sp/gp).
        regs = self._run(include_int=True, include_floats=False)
        assert regs == ["a0", "a1", "gp", "ra", "s0", "sp", "t0"]

    def test_includes_control_registers(self):
        # ra/sp/gp that appear in the disassembly are now picked up, not
        # excluded -- the framework supports targeting any GPR.
        regs = self._run(include_int=True, include_floats=False)
        for ctrl in ("ra", "sp", "gp"):
            assert ctrl in regs

    def test_extracts_only_used_float_registers(self):
        regs = self._run(include_int=False, include_floats=True)
        assert regs == ["fa0", "fs1", "ft2"]

    def test_both_classes_combined(self):
        regs = self._run(include_int=True, include_floats=True)
        assert regs == ["a0", "a1", "fa0", "fs1", "ft2", "gp", "ra",
                        "s0", "sp", "t0"]

    def test_empty_result_raises(self):
        completed = Mock(stdout="800000b0:\tnop\n", stderr="")
        with patch("fim.campaigns.register_campaign.subprocess.run",
                   return_value=completed):
            with pytest.raises(CampaignSetupError):
                extract_used_registers("fake.elf", "/fake/objdump")

    def test_missing_objdump_raises(self):
        with patch("fim.campaigns.register_campaign.subprocess.run",
                   side_effect=FileNotFoundError()):
            with pytest.raises(CampaignSetupError):
                extract_used_registers("fake.elf", "/missing/objdump")


def _used(text, arch, **include):
    completed = Mock(stdout=text, stderr="")
    with patch("fim.campaigns.register_campaign.subprocess.run", return_value=completed):
        return extract_used_registers("fake.elf", "/fake/objdump", arch=arch, **include)


_A64_OBJDUMP = """
  400078:\ta9bf7bfd \tstp\tx29, x30, [sp, #-16]!
  40007c:\t52800020 \tmov\tw0, #0x1
  400080:\t8b130294 \tadd\tx20, x20, x19
  400084:\t1e602800 \tfadd\td0, d0, d8
  400088:\t4ea01c01 \tmov\tv1.16b, v0.16b
"""

_ARM_OBJDUMP = """
    8000:\te92d4ff0 \tpush\t{r4, r5, sl, fp, lr}
    8004:\te3a00001 \tmov\tr0, #1
    8008:\te08cc003 \tadd\tip, ip, r3
    800c:\tee300a01 \tvadd.f32\ts0, s0, s2
"""


def test_auto_registers_reads_the_registers_of_the_elfs_architecture():
    """RISC-V names were searched for in any disassembly: AArch64 gave sp,
    which is refused there, and arm only fp and sp."""
    assert _used(_A64_OBJDUMP, "aarch64") == ["x0", "x19", "x20", "x29", "x30"]
    assert _used(_A64_OBJDUMP, "aarch64", include_int=False, include_floats=True) == \
        ["v0", "v1", "v8"]
    assert _used(_ARM_OBJDUMP, "arm") == \
        ["lr", "r0", "r3", "r4", "r5", "r10", "r11", "r12"]
    with pytest.raises(CampaignSetupError, match="include_floats"):
        _used(_ARM_OBJDUMP, "arm", include_floats=True)


@pytest.mark.parametrize("arch, text", [("aarch64", _A64_OBJDUMP), ("arm", _ARM_OBJDUMP)])
def test_every_autodetected_register_is_a_target_of_its_architecture(arch, text):
    from fim.campaigns.register_campaign import canonical_register
    for name in _used(text, arch):
        assert canonical_register(name, arch) == name


class TestTargetSelection:
    """Test random register target selection."""

    def test_select_injection_target(self, test_config_path):
        """Test target selection returns valid register."""
        campaign = RegisterCampaign(test_config_path)
        campaign.prng = SeededPRNG(seed=42)

        target_type, target_name = campaign._select_injection_target()

        assert target_type == "register"
        assert target_name in campaign._target_registers

    def test_select_injection_target_reproducible(self, test_config_path):
        """Test target selection is reproducible with same seed."""
        campaign1 = RegisterCampaign(test_config_path)
        campaign1.prng = SeededPRNG(seed=42)

        campaign2 = RegisterCampaign(test_config_path)
        campaign2.prng = SeededPRNG(seed=42)

        # Generate 10 targets from each
        targets1 = [campaign1._select_injection_target() for _ in range(10)]
        targets2 = [campaign2._select_injection_target() for _ in range(10)]

        # Should be identical sequences
        assert targets1 == targets2

    def test_select_injection_target_different_seeds(self, test_config_path):
        """Test different seeds produce different target sequences."""
        campaign1 = RegisterCampaign(test_config_path)
        campaign1.prng = SeededPRNG(seed=42)

        campaign2 = RegisterCampaign(test_config_path)
        campaign2.prng = SeededPRNG(seed=123)

        targets1 = [campaign1._select_injection_target() for _ in range(10)]
        targets2 = [campaign2._select_injection_target() for _ in range(10)]

        # Should be different (very unlikely to be same by chance)
        assert targets1 != targets2


class TestFaultInjection:
    """Test actual fault injection into registers."""

    def test_inject_fault_success(self, test_config_path):
        """Test successful fault injection."""
        campaign = RegisterCampaign(test_config_path)

        # Mock GDB controller
        mock_gdb = Mock()
        mock_gdb.read_register.return_value = 0x123456789ABCDEF0
        campaign.gdb = mock_gdb

        # Create fault model
        fault_model = SingleBitFlip(seed=42)

        # Inject fault
        original, faulty, bit_pos = campaign.inject_fault("x10", fault_model)

        # Verify GDB operations
        mock_gdb.read_register.assert_called_once_with("x10")
        mock_gdb.write_register.assert_called_once()

        # Verify fault was applied
        assert original == 0x123456789ABCDEF0
        assert faulty != original
        assert 0 <= bit_pos < 64

        # Verify exactly one bit changed
        xor_diff = original ^ faulty
        assert bin(xor_diff).count('1') == 1

    def test_inject_fault_with_verification(self, tmp_path):
        """Test fault injection with verification enabled."""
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
verify_injection: true
"""
        config_path = tmp_path / "verify_config.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))

        # Mock GDB controller with readback verification
        mock_gdb = Mock()
        original_value = 0xFFFFFFFFFFFFFFFF

        # read_register: first call returns original; second call (readback) must
        # return whatever write_register was called with (simulates successful write)
        written_values = []
        mock_gdb.write_register.side_effect = lambda reg, val: written_values.append(val)
        mock_gdb.read_register.side_effect = lambda reg: (
            original_value if not written_values else written_values[-1]
        )
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        original, faulty, bit_pos = campaign.inject_fault("x10", fault_model)

        # Should have read twice: initial read + verification read
        assert mock_gdb.read_register.call_count == 2

    def test_inject_fault_gdb_read_error(self, test_config_path):
        """Test fault injection handles GDB read errors."""
        campaign = RegisterCampaign(test_config_path)

        # Mock GDB controller that fails on read
        mock_gdb = Mock()
        mock_gdb.read_register.side_effect = GDBError("Failed to read register")
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError, match="Failed to inject fault"):
            campaign.inject_fault("x10", fault_model)

    def test_inject_fault_gdb_write_error(self, test_config_path):
        """Test fault injection handles GDB write errors."""
        campaign = RegisterCampaign(test_config_path)

        # Mock GDB controller that fails on write
        mock_gdb = Mock()
        mock_gdb.read_register.return_value = 0x123456789ABCDEF0
        mock_gdb.write_register.side_effect = GDBError("Failed to write register")
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError, match="Failed to inject fault"):
            campaign.inject_fault("x10", fault_model)

    def test_inject_fault_bit_width_respected(self, tmp_path):
        """Test fault injection respects configured bit width."""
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
bit_width: 32
"""
        config_path = tmp_path / "bit_width_config.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = RegisterCampaign(str(config_path))

        mock_gdb = Mock()
        mock_gdb.read_register.return_value = 0xFFFFFFFF
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        original, faulty, bit_pos = campaign.inject_fault("x10", fault_model)

        # Bit position should be within 32-bit range
        assert 0 <= bit_pos < 32


class TestRegisterCampaignIntegration:
    """Integration tests for RegisterCampaign."""

    def test_campaign_abstract_methods_implemented(self, test_config_path):
        """Test that RegisterCampaign implements all abstract methods."""
        campaign = RegisterCampaign(test_config_path)

        # Should be instantiable (not abstract)
        assert hasattr(campaign, 'inject_fault')
        assert hasattr(campaign, '_select_injection_target')
        assert callable(campaign.inject_fault)
        assert callable(campaign._select_injection_target)

    def test_all_valid_registers_available(self):
        """Test that VALID_REGISTERS contains all x1-x31."""
        assert len(VALID_REGISTERS) == 63  # x1-x31 (GP) + f0-f31 (float)
        for i in range(1, 32):
            assert f'x{i}' in VALID_REGISTERS
        for i in range(0, 32):
            assert f'f{i}' in VALID_REGISTERS

    def test_register_aliases_coverage(self):
        """Test that all standard RISC-V aliases are defined."""
        expected_aliases = [
            'ra', 'sp', 'gp', 'tp', 'fp',
            't0', 't1', 't2', 't3', 't4', 't5', 't6',
            's0', 's1', 's2', 's3', 's4', 's5', 's6', 's7', 's8', 's9', 's10', 's11',
            'a0', 'a1', 'a2', 'a3', 'a4', 'a5', 'a6', 'a7',
        ]

        for alias in expected_aliases:
            assert alias in REGISTER_ALIASES
            # Verify alias maps to valid register
            canonical = REGISTER_ALIASES[alias]
            assert canonical in VALID_REGISTERS


if __name__ == '__main__':
    pytest.main([__file__, '-v'])


class TestAutoRegistersWaitForTheElf:
    """auto_registers is resolved from the Build output, after setup().

    `hfim run` gives the campaign no elf_path: setup() finds the ELF. The
    constructor used to autodetect for `auto_registers: true` anyway and
    failed with "'RegisterCampaign' object has no attribute 'elf_path'".
    These go through the runner's own constructor call with the config
    `hfim run` writes, and only the objdump subprocess is replaced.
    """

    CONFIG = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [register]
auto_registers: true
include_floats: true
fault_model: single_bit_flip
timeout: 30
output_dir: results
"""

    def _campaign(self, tmp_path):
        config_path = tmp_path / "registers.yaml"
        config_path.write_text(self.CONFIG)
        build = tmp_path / "benchmarks" / "test_benchmark" / "build"
        build.mkdir(parents=True)
        elf = build / "test_benchmark_riscv64.elf"
        elf.write_bytes(b"\x7fELF")
        from fim.scripts.run_campaign import CampaignRunner
        runner = CampaignRunner(str(config_path))
        return runner._create_campaign(), str(elf)

    def test_constructor_does_not_resolve_auto(self, tmp_path):
        campaign, _ = self._campaign(tmp_path)
        assert campaign._target_registers_cache is None

    def test_before_setup_the_error_says_why(self, tmp_path):
        campaign, _ = self._campaign(tmp_path)
        with pytest.raises(CampaignSetupError, match="auto_registers needs the campaign's ELF"):
            _ = campaign._target_registers

    def test_after_setup_resolves_from_the_resolved_elf(self, tmp_path):
        campaign, elf = self._campaign(tmp_path)
        campaign.elf_path = elf   # what setup() assigns
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return Mock(stdout="  addi a0,a0,1\n  fld fa5,0(sp)\n  mv t0,ra\n", returncode=0)

        with patch("fim.utils.elf_parser.detect_elf_arch", return_value={"name": "riscv64"}), \
             patch("fim.campaigns.register_campaign._objdump_path_from_profile",
                   return_value="objdump"), \
             patch("fim.campaigns.register_campaign.subprocess.run", side_effect=fake_run):
            regs = campaign._target_registers
        assert seen["argv"][-1] == elf
        assert set(regs) == {"x10", "x2", "x5", "x1", "f15"}
