# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for MemoryCampaign class.

Tests memory fault injection campaign implementation including:
- Configuration validation
- Memory address selection
- Fault injection mechanics
- Different memory access sizes
- Address range validation
"""

import os
import pytest
from unittest.mock import Mock, patch, MagicMock

from fim.campaigns.memory_campaign import (
    DEFAULT_MEMORY_ACCESS_SIZE,
    MemoryCampaign,
    VALID_MEMORY_SIZES,
)
from fim.campaigns.base_campaign import (
    CampaignSetupError,
    CampaignExecutionError,
)
from fim.core.fault_models import SingleBitFlip
from fim.core.gdb_controller import GDBError
from fim.utils.prng import SeededPRNG
from fim.utils.elf_parser import ELFSymbolNotFoundError


@pytest.fixture
def test_config_path(tmp_path):
    """Create temporary config file for testing."""
    config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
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
def config_different_sizes(tmp_path):
    """Create configs with different memory access sizes."""
    configs = {}

    # Create build directory once
    build_dir = tmp_path / "build" / "test_benchmark"
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

    for size in VALID_MEMORY_SIZES:
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80002000
memory_access_size: {size}
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / f"size_{size}_config.yaml"
        config_path.write_text(config)

        configs[size] = str(config_path)

    return configs


class TestMemoryCampaignInitialization:
    """Test MemoryCampaign initialization and configuration validation.

    Memory range resolution is now deferred to setup() so that section names
    can be resolved via ELFParser. Tests that check resolved addresses call
    _validate_memory_range() directly after setting elf_parser=None (hex/int
    inputs don't need ELF), or via the section-resolution tests below.
    """

    def _resolved(self, campaign):
        """Helper: run _validate_memory_range with no elf_parser (hex/int only)."""
        campaign.elf_parser = None
        return campaign._validate_memory_range()

    def test_init_success(self, test_config_path):
        """Test successful initialization with valid config."""
        campaign = MemoryCampaign(test_config_path)

        assert campaign.config['benchmark'] == 'test_benchmark'
        assert campaign.config['seed'] == 42
        assert campaign._memory_access_size == 4
        # Range is resolved lazily - check via _validate_memory_range
        start, end = self._resolved(campaign)
        assert start == 0x80000000
        assert end == 0x80001000

    def test_init_hex_string_addresses(self, tmp_path):
        """Test initialization with hex string addresses."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: "0x80000000"
memory_end: "0x80001000"
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "hex_string_config.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))
        start, end = self._resolved(campaign)

        assert start == 0x80000000
        assert end == 0x80001000

    def test_init_decimal_addresses(self, tmp_path):
        """Test initialization with decimal addresses."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 2147483648
memory_end: 2147487744
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "decimal_config.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))
        start, end = self._resolved(campaign)

        assert start == 2147483648  # 0x80000000
        assert end == 2147487744    # 0x80001000

    def test_init_no_memory_start(self, tmp_path):
        """Test that missing memory_start is caught (by config loader at __init__)."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_end: 0x80001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "no_start.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # config.py validates memory_start presence at load time
        with pytest.raises(CampaignSetupError, match="memory_start"):
            MemoryCampaign(str(config_path))

    def test_init_no_memory_end(self, tmp_path):
        """Test that missing memory_end is caught (by config loader at __init__)."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "no_end.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # config.py validates memory_end presence at load time
        with pytest.raises(CampaignSetupError, match="memory_end"):
            MemoryCampaign(str(config_path))

    def test_init_invalid_memory_start(self, tmp_path):
        """Test initialization fails with invalid memory_start (caught by config loader)."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: "invalid"
memory_end: 0x80001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "invalid_start.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # Config validation catches non-section, non-hex strings in load_config
        with pytest.raises(CampaignSetupError, match="Failed to load configuration"):
            MemoryCampaign(str(config_path))

    def test_init_negative_memory_start(self, tmp_path):
        """Test validation fails with negative memory_start."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: -100
memory_end: 0x80001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "negative_start.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))
        with pytest.raises(CampaignSetupError, match="must be >= 0"):
            self._resolved(campaign)

    def test_init_end_before_start(self, tmp_path):
        """Test initialization fails when memory_end <= memory_start (config loader)."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80001000
memory_end: 0x80000000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "end_before_start.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # Config validation catches end <= start
        with pytest.raises(CampaignSetupError, match="Failed to load configuration"):
            MemoryCampaign(str(config_path))

    def test_init_range_too_small(self, tmp_path):
        """Test validation fails when range is smaller than access size."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80000002
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "range_too_small.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))
        with pytest.raises(CampaignSetupError, match="Memory range too small"):
            self._resolved(campaign)

    def test_init_invalid_access_size(self, tmp_path):
        """Test initialization fails with invalid access size."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80001000
memory_access_size: 3
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "invalid_size.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        # Config validation happens in load_config
        with pytest.raises(CampaignSetupError, match="Failed to load configuration"):
            MemoryCampaign(str(config_path))

    def test_init_default_access_size(self, tmp_path):
        """The default access size is 1 byte: injection is a one-byte
        read-modify-write, so a wider default promised bits that never flip."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80001000
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "default_size.yaml"
        config_path.write_text(config)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))

        assert campaign._memory_access_size == DEFAULT_MEMORY_ACCESS_SIZE == 1

    def test_init_all_valid_sizes(self, config_different_sizes):
        """Test initialization with all valid access sizes."""
        for size, config_path in config_different_sizes.items():
            campaign = MemoryCampaign(config_path)
            assert campaign._memory_access_size == size


def _setup_range(campaign):
    """Helper: resolve and assign _memory_start/_memory_end for campaigns using hex addresses."""
    campaign.elf_parser = None
    campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()


class TestTargetSelection:
    """Test random memory address target selection."""

    def test_select_injection_target(self, test_config_path):
        """Test target selection returns valid memory address."""
        campaign = MemoryCampaign(test_config_path)
        _setup_range(campaign)
        campaign.prng = SeededPRNG(seed=42)

        target_type, target_name = campaign._select_injection_target()

        assert target_type == "memory"
        assert target_name.startswith("0x")
        address = int(target_name, 0)
        assert campaign._memory_start <= address < campaign._memory_end

    def test_select_injection_target_aligned(self, test_config_path):
        """Test target addresses are aligned to access size."""
        campaign = MemoryCampaign(test_config_path)
        _setup_range(campaign)
        campaign.prng = SeededPRNG(seed=42)

        for _ in range(20):
            target_type, target_name = campaign._select_injection_target()
            address = int(target_name, 0)
            assert address % campaign._memory_access_size == 0

    def test_select_injection_target_reproducible(self, test_config_path):
        """Test target selection is reproducible with same seed."""
        campaign1 = MemoryCampaign(test_config_path)
        _setup_range(campaign1)
        campaign1.prng = SeededPRNG(seed=42)

        campaign2 = MemoryCampaign(test_config_path)
        _setup_range(campaign2)
        campaign2.prng = SeededPRNG(seed=42)

        targets1 = [campaign1._select_injection_target() for _ in range(10)]
        targets2 = [campaign2._select_injection_target() for _ in range(10)]

        assert targets1 == targets2

    def test_select_injection_target_different_seeds(self, test_config_path):
        """Test different seeds produce different target sequences."""
        campaign1 = MemoryCampaign(test_config_path)
        _setup_range(campaign1)
        campaign1.prng = SeededPRNG(seed=42)

        campaign2 = MemoryCampaign(test_config_path)
        _setup_range(campaign2)
        campaign2.prng = SeededPRNG(seed=123)

        targets1 = [campaign1._select_injection_target() for _ in range(10)]
        targets2 = [campaign2._select_injection_target() for _ in range(10)]

        assert targets1 != targets2

    def test_select_injection_target_distribution(self, test_config_path):
        """Test target selection covers the address range."""
        campaign = MemoryCampaign(test_config_path)
        _setup_range(campaign)
        campaign.prng = SeededPRNG(seed=42)

        targets = [campaign._select_injection_target()[1] for _ in range(100)]
        addresses = [int(t, 0) for t in targets]

        unique_addresses = set(addresses)
        assert len(unique_addresses) > 10

        for addr in addresses:
            assert campaign._memory_start <= addr < campaign._memory_end


class TestFaultInjection:
    """Test actual fault injection into memory."""

    def test_inject_fault_success(self, test_config_path):
        """Test successful fault injection into memory."""
        campaign = MemoryCampaign(test_config_path)

        # Mock GDB controller
        mock_gdb = Mock()
        original_bytes = b"\x12\x34\x56\x78"  # 0x78563412 in little-endian
        mock_gdb.read_memory.return_value = original_bytes
        campaign.gdb = mock_gdb

        # Create fault model
        fault_model = SingleBitFlip(seed=42)

        # Inject fault at address
        original, faulty, bit_pos = campaign.inject_fault("0x80000100", fault_model)

        # Verify GDB operations
        mock_gdb.read_memory.assert_called_once_with(0x80000100, 4)
        mock_gdb.write_memory.assert_called_once()

        # Verify fault was applied
        assert original == 0x78563412
        assert faulty != original
        assert 0 <= bit_pos < 32

        # Verify exactly one bit changed
        xor_diff = original ^ faulty
        assert bin(xor_diff).count('1') == 1

    def test_inject_fault_different_sizes(self, config_different_sizes):
        """Test fault injection with different memory access sizes."""
        for size, config_path in config_different_sizes.items():
            campaign = MemoryCampaign(config_path)

            # Create mock data of appropriate size
            original_bytes = b"\xFF" * size
            mock_gdb = Mock()
            mock_gdb.read_memory.return_value = original_bytes
            campaign.gdb = mock_gdb

            fault_model = SingleBitFlip(seed=42)
            original, faulty, bit_pos = campaign.inject_fault("0x80000100", fault_model)

            # Verify correct size was read/written
            mock_gdb.read_memory.assert_called_once_with(0x80000100, size)
            write_call = mock_gdb.write_memory.call_args
            assert write_call[0][2] == size  # Third argument is size

            # Verify bit position is within expected range
            assert 0 <= bit_pos < (size * 8)

    def test_inject_fault_with_verification(self, tmp_path):
        """Test fault injection with verification enabled."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80001000
memory_access_size: 4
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

        campaign = MemoryCampaign(str(config_path))

        # Mock GDB controller with readback verification
        mock_gdb = Mock()
        original_bytes = b"\xFF\xFF\xFF\xFF"

        # write_memory captures what was written; read_memory returns original on
        # first call and the written value on subsequent calls (simulates successful write)
        written_values = []
        mock_gdb.write_memory.side_effect = lambda addr, val, size: written_values.append(val)
        def _read(addr, size):
            if not written_values:
                return original_bytes
            return written_values[-1].to_bytes(size, byteorder='little')
        mock_gdb.read_memory.side_effect = _read
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        original, faulty, bit_pos = campaign.inject_fault("0x80000100", fault_model)

        # Should have read twice: initial read + verification read
        assert mock_gdb.read_memory.call_count == 2

    def test_inject_fault_invalid_address_format(self, test_config_path):
        """Test fault injection handles invalid address format."""
        campaign = MemoryCampaign(test_config_path)
        campaign.gdb = Mock()

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError, match="Invalid memory address format"):
            campaign.inject_fault("invalid_address", fault_model)

    def test_inject_fault_gdb_read_error(self, test_config_path):
        """Test fault injection handles GDB read errors."""
        campaign = MemoryCampaign(test_config_path)

        # Mock GDB controller that fails on read
        mock_gdb = Mock()
        mock_gdb.read_memory.side_effect = GDBError("Failed to read memory")
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError, match="Failed to inject fault"):
            campaign.inject_fault("0x80000100", fault_model)

    def test_inject_fault_gdb_write_error(self, test_config_path):
        """Test fault injection handles GDB write errors."""
        campaign = MemoryCampaign(test_config_path)

        # Mock GDB controller that fails on write
        mock_gdb = Mock()
        mock_gdb.read_memory.return_value = b"\x12\x34\x56\x78"
        mock_gdb.write_memory.side_effect = GDBError("Failed to write memory")
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError, match="Failed to inject fault"):
            campaign.inject_fault("0x80000100", fault_model)

    def test_inject_fault_little_endian_conversion(self, test_config_path):
        """Test that memory values are correctly converted from little-endian."""
        campaign = MemoryCampaign(test_config_path)

        # Mock GDB with known little-endian bytes
        mock_gdb = Mock()
        # Bytes: 0x01 0x02 0x03 0x04 -> Value: 0x04030201 (little-endian)
        mock_gdb.read_memory.return_value = b"\x01\x02\x03\x04"
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        original, faulty, bit_pos = campaign.inject_fault("0x80000000", fault_model)

        # Verify correct little-endian conversion
        assert original == 0x04030201

    def test_inject_fault_bit_width_default(self, test_config_path):
        """Test fault injection uses default bit width from access size."""
        campaign = MemoryCampaign(test_config_path)

        mock_gdb = Mock()
        mock_gdb.read_memory.return_value = b"\xFF\xFF\xFF\xFF"
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        original, faulty, bit_pos = campaign.inject_fault("0x80000000", fault_model)

        # Default bit width should be 4 bytes * 8 = 32 bits
        assert 0 <= bit_pos < 32


class TestMemoryCampaignIntegration:
    """Integration tests for MemoryCampaign."""

    def test_campaign_abstract_methods_implemented(self, test_config_path):
        """Test that MemoryCampaign implements all abstract methods."""
        campaign = MemoryCampaign(test_config_path)

        # Should be instantiable (not abstract)
        assert hasattr(campaign, 'inject_fault')
        assert hasattr(campaign, '_select_injection_target')
        assert callable(campaign.inject_fault)
        assert callable(campaign._select_injection_target)

    def test_valid_memory_sizes_constant(self):
        """Test that VALID_MEMORY_SIZES contains expected values."""
        assert sorted(VALID_MEMORY_SIZES) == [1, 2, 4, 8]

    def test_memory_range_calculation(self, test_config_path):
        """Test memory range is calculated correctly."""
        campaign = MemoryCampaign(test_config_path)
        campaign.elf_parser = None
        start, end = campaign._validate_memory_range()

        expected_range = 0x80001000 - 0x80000000
        actual_range = end - start

        assert actual_range == expected_range
        assert actual_range == 4096  # 0x1000


class TestSectionNameResolution:
    """Tests for ELF section name resolution in memory_start / memory_end."""

    def _make_config(self, tmp_path, memory_start, memory_end, extra=""):
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: {memory_start}
memory_end: {memory_end}
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
{extra}
"""
        config_path = tmp_path / "section_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        return str(config_path)

    def _mock_elf_parser(self, sections):
        """Return a mock ELFParser that returns the given sections dict."""
        from fim.utils.elf_parser import ELFSectionNotFoundError as _ESNFE
        mock_parser = Mock()

        def _get(name):
            if name not in sections:
                raise _ESNFE(f"Section '{name}' not found")
            return sections[name]

        mock_parser.get_section_info.side_effect = _get
        mock_parser.get_section_info_safe.side_effect = _get
        mock_parser.get_all_sections.return_value = sections
        return mock_parser

    def test_section_name_start_and_end_resolve(self, tmp_path):
        """Both memory_start and memory_end as section names resolve correctly."""
        config_path = self._make_config(tmp_path, '".bss"', '".bss"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80010000, 0x2000)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80010000          # section start
        assert end == 0x80010000 + 0x2000   # section end (start + size)

    def test_section_name_start_hex_end(self, tmp_path):
        """memory_start as section name, memory_end as hex string."""
        config_path = self._make_config(tmp_path, '".data"', '"0x80012000"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.data': (0x80010000, 0x1000)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80010000
        assert end == 0x80012000

    def test_hex_start_section_end(self, tmp_path):
        """memory_start as hex, memory_end as section name."""
        config_path = self._make_config(tmp_path, '"0x80010000"', '".bss"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80011000, 0x500)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80010000
        assert end == 0x80011000 + 0x500

    def test_text_section_resolves(self, tmp_path):
        """'.text' section resolves to correct addresses."""
        config_path = self._make_config(tmp_path, '".text"', '".text"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.text': (0x80000000, 0x8000)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80000000
        assert end == 0x80000000 + 0x8000

    def test_rodata_section_resolves(self, tmp_path):
        """'.rodata' section resolves correctly."""
        config_path = self._make_config(tmp_path, '".rodata"', '".rodata"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.rodata': (0x80008000, 0x400)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80008000
        assert end == 0x80008000 + 0x400

    def test_unknown_section_raises(self, tmp_path):
        """Unknown section name raises CampaignSetupError with available list."""
        from fim.utils.elf_parser import ELFSectionNotFoundError
        config_path = self._make_config(tmp_path, '".nonexistent"', '".nonexistent"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        mock_parser.get_section_info.side_effect = ELFSectionNotFoundError("not found")
        mock_parser.get_section_info_safe.side_effect = ELFSectionNotFoundError("not found")
        mock_parser.get_all_sections.return_value = {'.text': (0x80000000, 0x1000), '.bss': (0x80001000, 0x100)}
        campaign.elf_parser = mock_parser

        with pytest.raises(CampaignSetupError, match=".nonexistent"):
            campaign._validate_memory_range()

    def test_no_elf_parser_with_section_name_raises(self, tmp_path):
        """Section name without elf_parser raises CampaignSetupError."""
        config_path = self._make_config(tmp_path, '".bss"', '".bss"')
        campaign = MemoryCampaign(config_path)
        campaign.elf_parser = None  # explicitly unset

        with pytest.raises(CampaignSetupError, match="ELF parser"):
            campaign._validate_memory_range()

    def test_resolve_addr_hex_string(self, tmp_path):
        """_resolve_addr handles hex strings without ELF parser."""
        config_path = self._make_config(tmp_path, '"0x80000000"', '"0x80001000"')
        campaign = MemoryCampaign(config_path)
        campaign.elf_parser = None

        assert campaign._resolve_addr("0x80000000", "memory_start") == 0x80000000
        assert campaign._resolve_addr("0x80001000", "memory_end") == 0x80001000

    def test_resolve_addr_integer(self, tmp_path):
        """_resolve_addr handles plain integers."""
        config_path = self._make_config(tmp_path, '"0x80000000"', '"0x80001000"')
        campaign = MemoryCampaign(config_path)
        campaign.elf_parser = None

        assert campaign._resolve_addr(0x80000000, "memory_start") == 0x80000000

    def test_section_range_used_in_target_selection(self, tmp_path):
        """Addresses selected by PRNG fall within section bounds."""
        config_path = self._make_config(tmp_path, '".bss"', '".bss"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80010000, 0x2000)})
        campaign.elf_parser = mock_parser
        campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()
        campaign.prng = SeededPRNG(seed=42)

        for _ in range(20):
            _, addr_str = campaign._select_injection_target()
            addr = int(addr_str, 0)
            assert 0x80010000 <= addr < 0x80010000 + 0x2000
            assert addr % campaign._memory_access_size == 0


class TestRustSections:
    """
    Tests for Rust-specific ELF sections as injection targets.

    Covers .rela.dyn, .data.rel.ro, and valid Rust data sections.
    Uses mock ELFParser so no real ELF is needed.
    """

    def _make_config(self, tmp_path, memory_start, memory_end):
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: {memory_start}
memory_end: {memory_end}
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "rust_section_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        return str(config_path)

    def test_rela_dyn_zero_address_raises_setup_error(self, tmp_path):
        """
        .rela.dyn with sh_addr=0 raises CampaignSetupError with a meaningful message.

        .rela.dyn is a relocation table - not mapped into the process address
        space in PIE binaries (addr=0). Injecting there is wrong and must be caught.
        """
        from fim.utils.elf_parser import ELFParserError
        config_path = self._make_config(tmp_path, '".rela.dyn"', '".rela.dyn"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        # Simulate section with zero address (typical for .rela.dyn in PIE)
        mock_parser.get_section_info_safe.side_effect = ELFParserError(
            "Section '.rela.dyn' has address 0x0 - it is a relocation/metadata "
            "section not mapped into the process address space."
        )
        campaign.elf_parser = mock_parser

        with pytest.raises(CampaignSetupError, match="rela.dyn"):
            campaign._validate_memory_range()

    def test_data_rel_ro_zero_address_raises_setup_error(self, tmp_path):
        """
        .data.rel.ro with sh_addr=0 (PIE binary) raises CampaignSetupError.

        In a static RISC-V binary, .data.rel.ro has a real address and IS
        injectable. In a PIE ELF (unusual for bare-metal), addr=0 and injection
        makes no sense.
        """
        from fim.utils.elf_parser import ELFParserError
        config_path = self._make_config(tmp_path, '".data.rel.ro"', '".data.rel.ro"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        mock_parser.get_section_info_safe.side_effect = ELFParserError(
            "Section '.data.rel.ro' has address 0x0 - not mapped into the process address space."
        )
        campaign.elf_parser = mock_parser

        with pytest.raises(CampaignSetupError, match="data.rel.ro"):
            campaign._validate_memory_range()

    def test_data_rel_ro_with_valid_address_resolves(self, tmp_path):
        """
        .data.rel.ro with a real address (static Rust binary) resolves correctly.

        rustc --emit=obj + ld with --static produces a .data.rel.ro section that
        IS mapped into memory.  The injector must accept it.
        """
        config_path = self._make_config(tmp_path, '".data.rel.ro"', '".data.rel.ro"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        # Static binary: .data.rel.ro has real address
        mock_parser.get_section_info_safe.return_value = (0x80009000, 0x400)
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()
        assert start == 0x80009000
        assert end == 0x80009000 + 0x400

    def test_rela_dyn_with_valid_address_resolves(self, tmp_path):
        """
        .rela.dyn with a real address (uncommon but valid static relocation table).

        If the linker places .rela.dyn at a real address, the injector should
        accept it just like any other section.
        """
        config_path = self._make_config(tmp_path, '".rela.dyn"', '".rela.dyn"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        mock_parser.get_section_info_safe.return_value = (0x80007000, 0x180)
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()
        assert start == 0x80007000
        assert end == 0x80007000 + 0x180

    def test_rust_bss_section_injects_normally(self, tmp_path):
        """
        Rust .bss resolves and allows target selection.

        rustc emits .bss for zero-initialized statics - functionally identical
        to C's .bss from the injector's perspective.
        """
        from fim.utils.prng import SeededPRNG
        config_path = self._make_config(tmp_path, '".bss"', '".bss"')
        campaign = MemoryCampaign(config_path)

        mock_parser = Mock()
        mock_parser.get_section_info_safe.return_value = (0x80015000, 0x8000)
        campaign.elf_parser = mock_parser
        campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()
        campaign.prng = SeededPRNG(seed=7)

        for _ in range(10):
            _, addr_str = campaign._select_injection_target()
            addr = int(addr_str, 0)
            assert 0x80015000 <= addr < 0x80015000 + 0x8000
            assert addr % 4 == 0

    def test_mixed_section_and_hex_for_rust(self, tmp_path):
        """
        memory_start as .data.rel.ro section name, memory_end as hex - mixed config.

        Allows targeting only the initialized relro data, not the full writable range.
        """
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: ".data.rel.ro"
memory_end: "0x8000a000"
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "mixed_rust.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        campaign = MemoryCampaign(str(config_path))

        mock_parser = Mock()
        mock_parser.get_section_info_safe.return_value = (0x80009000, 0x400)
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()
        assert start == 0x80009000   # from .data.rel.ro section start
        assert end == 0x8000a000     # from hex memory_end


# ---------------------------------------------------------------------------
# Mixed section name + hex address config
# ---------------------------------------------------------------------------

class TestMixedAddressConfig:
    """
    Verify that a campaign correctly resolves a config where
    memory_start is a section name (resolved via ELFParser) and
    memory_end is a plain hex string - and that the resulting range
    is valid (start < end, both non-negative).
    """

    def _make_config(self, tmp_path, memory_start, memory_end):
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: {memory_start}
memory_end: {memory_end}
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "mixed_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        return str(config_path)

    def _mock_elf_parser(self, sections):
        """Return a mock ELFParser that serves the given sections dict."""
        from fim.utils.elf_parser import ELFSectionNotFoundError as _ESNFE
        mock_parser = MagicMock()

        def _get(name):
            if name not in sections:
                raise _ESNFE(f"Section '{name}' not found")
            return sections[name]

        mock_parser.get_section_info.side_effect = _get
        mock_parser.get_section_info_safe.side_effect = _get
        mock_parser.get_all_sections.return_value = sections
        return mock_parser

    def test_bss_section_start_hex_end_resolves_valid_range(self, tmp_path):
        """
        memory_start: ".bss"  resolved to a real address via ELFParser,
        memory_end:   "0x80012000" as hex string.

        Verifies that both resolve correctly and start < end (valid range).
        """
        # .bss at 0x80010000, size 0x1000  → section end = 0x80011000
        # memory_end hex = 0x80012000  → range is 0x80010000..0x80012000
        config_path = self._make_config(tmp_path, '".bss"', '"0x80012000"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80010000, 0x1000)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80010000, (
            f"Expected start=0x80010000 (.bss section address), got 0x{start:x}"
        )
        assert end == 0x80012000, (
            f"Expected end=0x80012000 (hex config value), got 0x{end:x}"
        )
        assert start < end, "start must be strictly less than end for a valid range"
        assert start >= 0 and end >= 0, "Both addresses must be non-negative"

    def test_data_section_start_hex_end_resolves_valid_range(self, tmp_path):
        """
        memory_start: ".data"  resolved via ELFParser,
        memory_end:   "0x80012000" as hex string.

        The range must be valid and cover the .data section.
        """
        # .data at 0x80008000, size 0x2000 → section end = 0x8000a000
        # memory_end hex = 0x80012000
        config_path = self._make_config(tmp_path, '".data"', '"0x80012000"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.data': (0x80008000, 0x2000)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80008000
        assert end == 0x80012000
        assert start < end

    def test_hex_start_section_end_resolves_valid_range(self, tmp_path):
        """
        memory_start: "0x80010000" as hex string,
        memory_end:   ".bss"       resolved to section end via ELFParser.

        Verifies the reverse mixed order also works correctly.
        """
        # hex start = 0x80010000
        # .bss at 0x80011000, size 0x500 → section end = 0x80011500
        config_path = self._make_config(tmp_path, '"0x80010000"', '".bss"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80011000, 0x500)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80010000
        assert end == 0x80011000 + 0x500  # section end = start + size
        assert start < end

    def test_mixed_range_permits_target_selection(self, tmp_path):
        """
        End-to-end: once a mixed config is resolved, PRNG-selected target
        addresses must fall within [start, end) and be aligned to access size.
        """
        from fim.utils.prng import SeededPRNG

        config_path = self._make_config(tmp_path, '".bss"', '"0x80012000"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80010000, 0x2000)})
        campaign.elf_parser = mock_parser
        campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()
        campaign.prng = SeededPRNG(seed=42)

        for _ in range(20):
            _, addr_str = campaign._select_injection_target()
            addr = int(addr_str, 0)
            assert campaign._memory_start <= addr < campaign._memory_end, (
                f"Address 0x{addr:x} outside range "
                f"[0x{campaign._memory_start:x}, 0x{campaign._memory_end:x})"
            )
            assert addr % campaign._memory_access_size == 0, (
                f"Address 0x{addr:x} not aligned to {campaign._memory_access_size} bytes"
            )

    def test_mixed_range_end_before_start_raises(self, tmp_path):
        """
        If the section address exceeds the hex memory_end, the resolved range
        is invalid (start >= end) and must raise CampaignSetupError.
        """
        # .bss starts at 0x80020000 but hex end is only 0x80012000 → invalid
        config_path = self._make_config(tmp_path, '".bss"', '"0x80012000"')
        campaign = MemoryCampaign(config_path)

        mock_parser = self._mock_elf_parser({'.bss': (0x80020000, 0x1000)})
        campaign.elf_parser = mock_parser

        with pytest.raises(CampaignSetupError):
            campaign._validate_memory_range()


# ---------------------------------------------------------------------------
# Mixed section name + hex address config (resolution)
# ---------------------------------------------------------------------------

class TestMixedAddressResolution:
    """
    Verify that a campaign correctly resolves a config where
    memory_start is a section name (resolved via ELFParser) and
    memory_end is a plain hex string.
    """

    def _make_config(self, tmp_path, memory_start, memory_end):
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: {memory_start}
memory_end: {memory_end}
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "mixed_addr_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        return str(config_path)

    def _mock_elf_parser(self, sections):
        """Return a mock ELFParser that serves the given sections dict."""
        from fim.utils.elf_parser import ELFSectionNotFoundError as _ESNFE
        mock_parser = MagicMock()

        def _get(name):
            if name not in sections:
                raise _ESNFE(f"Section '{name}' not found")
            return sections[name]

        mock_parser.get_section_info.side_effect = _get
        mock_parser.get_section_info_safe.side_effect = _get
        mock_parser.get_all_sections.return_value = sections
        return mock_parser

    def test_section_name_start_with_hex_end(self, tmp_path):
        """
        memory_start=".bss" resolved to address 0x80003000 via ELF parser
        (section at 0x80003000, size 512).
        memory_end="0x80003200" parsed as plain hex.

        Campaign must resolve:
          start == 0x80003000   (section start address from ELF)
          end   == 0x80003200   (raw hex value from config)
        """
        config_path = self._make_config(tmp_path, '".bss"', '"0x80003200"')
        campaign = MemoryCampaign(config_path)

        # Mock ELF parser: .bss at 0x80003000, size 512
        mock_parser = self._mock_elf_parser({'.bss': (0x80003000, 512)})
        campaign.elf_parser = mock_parser

        start, end = campaign._validate_memory_range()

        assert start == 0x80003000, (
            f"Expected start=0x80003000 from .bss section, got 0x{start:x}"
        )
        assert end == 0x80003200, (
            f"Expected end=0x80003200 from hex config, got 0x{end:x}"
        )
        assert start < end, "Resolved start must be strictly less than end"


# ---------------------------------------------------------------------------
# verify_injection only logs a warning, never raises
# ---------------------------------------------------------------------------

class TestVerifyInjection:
    """
    Silent-failure gap: inject_fault honours ``verify_injection: true`` by
    reading back the written value, but a mismatch only emits a warning log -
    no exception is raised.

    Tests:
    1. ``test_verify_injection_false_no_readback`` – default config (verify=False)
       must issue no post-write GDB read.
    2. ``test_verify_injection_true_mismatch_should_raise`` – with verify=True,
       a readback that disagrees with the written value should raise
       CampaignExecutionError.  Marked xfail while the warning-only behaviour
       is still in place.
    """

    def _make_campaign(self, tmp_path, verify: bool = False) -> "MemoryCampaign":
        """Return a MemoryCampaign whose config optionally enables verify_injection."""
        cfg_lines = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
memory_start: 0x80000000
memory_end: 0x80001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        if verify:
            cfg_lines += "verify_injection: true\n"
        config_path = tmp_path / "verify_cfg.yaml"
        config_path.write_text(cfg_lines)

        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")

        return MemoryCampaign(str(config_path))

    def test_verify_injection_false_no_readback(self, tmp_path):
        """
        DEFAULT (verify_injection=False): inject_fault performs exactly one
        GDB read (the pre-injection original value read) and no post-write
        readback.  The read_memory mock is checked for call count == 1.
        """
        campaign = self._make_campaign(tmp_path, verify=False)

        mock_gdb = Mock()
        # Single read: the original bytes before the fault is applied.
        mock_gdb.read_memory.return_value = b"\xFF\xFF\xFF\xFF"
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)
        campaign.inject_fault("0x80000100", fault_model)

        # Only the pre-injection read; no post-write readback.
        assert mock_gdb.read_memory.call_count == 1, (
            "GAP CONFIRMED: with verify_injection=False, read_memory is called "
            "exactly once (pre-injection read); no post-write readback is issued."
        )

    def test_verify_injection_true_mismatch_should_raise(self, tmp_path):
        """
        With verify_injection=True, when the readback returns a value
        different from the injected faulty value, inject_fault raises
        CampaignExecutionError. (Implemented in
        memory_campaign.py:367-373.)

        Mock wiring (4-byte target, original=0xFFFFFFFF):
          - read_memory call 1 (pre-injection) -> b"\\xFF\\xFF\\xFF\\xFF"
          - read_memory call 2 (readback)       -> b"\\xFF\\xFF\\xFF\\xFF"
            (original value, meaning the write did NOT land)

        The fault model flips exactly one bit, so the written faulty value
        differs from 0xFFFFFFFF.  A readback returning the original bytes is
        therefore a clear mismatch.

        Marked xfail while only a warning is logged.
        """
        campaign = self._make_campaign(tmp_path, verify=True)

        mock_gdb = Mock()
        original_bytes = b"\xFF\xFF\xFF\xFF"
        # Readback returns the SAME original bytes - the write did not land.
        mock_gdb.read_memory.side_effect = [original_bytes, original_bytes]
        campaign.gdb = mock_gdb

        fault_model = SingleBitFlip(seed=42)

        with pytest.raises(CampaignExecutionError):
            campaign.inject_fault("0x80000100", fault_model)


class TestTargetVariableResolution:
    """target_variable -> [addr, addr+size).

    Size comes from the ELF symbol table (st_size), so a named data variable
    resolves to its exact storage range with no DWARF / no manual size. A code
    symbol is rejected (memory injection needs a data site).
    """

    def _campaign_with(self, tmp_path, target_variable):
        config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
target_variable: "{target_variable}"
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "var_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        return MemoryCampaign(str(config_path))

    def test_data_variable_resolves_to_full_extent(self, tmp_path):
        """A float[4] (st_size=16) resolves to a 16-byte range, not 4."""
        campaign = self._campaign_with(tmp_path, "tau")
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.return_value = (0x80000638, 16, True)

        start, end = campaign._validate_memory_range()

        assert start == 0x80000638
        assert end == 0x80000648  # 16 bytes, the full array extent
        campaign.elf_parser.get_object_symbol.assert_called_once_with("tau")

    def test_scalar_variable_range(self, tmp_path):
        """An int (st_size=4) resolves to a 4-byte range."""
        campaign = self._campaign_with(tmp_path, "loop_count")
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.return_value = (0x80000648, 4, True)

        start, end = campaign._validate_memory_range()

        assert (start, end) == (0x80000648, 0x8000064c)

    def test_code_symbol_rejected(self, tmp_path):
        """A function/label symbol (is_data=False) is rejected."""
        campaign = self._campaign_with(tmp_path, "main")
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.return_value = (0x80000266, 446, False)

        with pytest.raises(CampaignSetupError, match="code symbol"):
            campaign._validate_memory_range()

    def test_missing_symbol_rejected(self, tmp_path):
        """A name absent from the symbol table is rejected with guidance."""
        campaign = self._campaign_with(tmp_path, "no_such_var")
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.side_effect = ELFSymbolNotFoundError("nope")

        with pytest.raises(CampaignSetupError, match="not found"):
            campaign._validate_memory_range()

    def test_zero_size_symbol_rejected(self, tmp_path):
        """A data symbol with st_size=0 cannot bound a range."""
        campaign = self._campaign_with(tmp_path, "weird")
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.return_value = (0x80000700, 0, True)

        with pytest.raises(CampaignSetupError, match="zero size"):
            campaign._validate_memory_range()

    def test_target_variable_takes_precedence_over_range(self, tmp_path):
        """When target_variable is set, memory_start/end are ignored."""
        config = """
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
target_variable: "tau"
memory_start: 0x90000000
memory_end: 0x90001000
memory_access_size: 4
fault_model: single_bit_flip
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
"""
        config_path = tmp_path / "prec_config.yaml"
        config_path.write_text(config)
        build_dir = tmp_path / "build" / "test_benchmark"
        build_dir.mkdir(parents=True, exist_ok=True)
        (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
        campaign = MemoryCampaign(str(config_path))
        campaign.elf_parser = Mock()
        campaign.elf_parser.get_object_symbol.return_value = (0x80000638, 16, True)

        start, end = campaign._validate_memory_range()

        assert (start, end) == (0x80000638, 0x80000648)  # variable wins


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
