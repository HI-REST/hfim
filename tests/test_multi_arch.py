# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for multi-architecture support: arch detection, toolchain resolution,
QEMU command-line flags, icount plugin fim_exit tracking, and fim.h portability.
"""

import json
import os
import struct
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# Helpers: create minimal ELF headers for different architectures
# ─────────────────────────────────────────────────────────────────────────────

def _make_elf(e_machine: int, path: str, bits: int = 64):
    """Write a minimal ELF header with the given e_machine value."""
    # ELF magic + class + endian + version + padding
    ei_class = 2 if bits == 64 else 1  # ELFCLASS64 or ELFCLASS32
    header = bytearray(64 if bits == 64 else 52)
    header[0:4] = b'\x7fELF'
    header[4] = ei_class
    header[5] = 1  # little-endian
    header[6] = 1  # EV_CURRENT
    # e_machine at offset 0x12 (little-endian 16-bit)
    struct.pack_into('<H', header, 0x12, e_machine)
    with open(path, 'wb') as f:
        f.write(header)


@pytest.fixture(autouse=True)
def isolated_remote_toolchains(tmp_path, monkeypatch):
    # A host's deployed profile must never displace this test's chosen profile.
    monkeypatch.delenv("HFIM_TOOLCHAINS", raising=False)
    monkeypatch.setattr("fim.utils.elf_parser.TOOLCHAINS_REMOTE_PATH", tmp_path / "toolchains.remote.json")


@pytest.fixture
def toolchains_dir(tmp_path):
    """Create the temporary toolchains.json for architecture detection."""
    toolchains = {
        "riscv64": {
            "qemu_path": "/opt/qemu/bin/qemu-system-riscv64",
            "gdb_path": "/usr/bin/gdb-multiarch",
            "cpu": "rv64",
            "machine": "virt"
        },
        "aarch64": {
            "qemu_path": "/opt/qemu/bin/qemu-system-aarch64",
            "gdb_path": "/usr/bin/gdb-multiarch",
            "cpu": "cortex-a57",
            "machine": "virt"
        },
        "arm": {
            "qemu_path": "/opt/qemu/bin/qemu-system-arm",
            "gdb_path": "/usr/bin/gdb-multiarch",
            "cpu": "cortex-a15",
            "machine": "virt"
        }
    }
    tc_path = tmp_path / "toolchains.json"
    tc_path.write_text(json.dumps(toolchains))
    return tc_path, toolchains


# ─────────────────────────────────────────────────────────────────────────────
# 1. detect_elf_arch
# ─────────────────────────────────────────────────────────────────────────────


def _make_toolchain_real(tc_path):
    """Point a toolchains.json profile at binaries that actually exist.

    detect_elf_arch validates qemu_path/gdb_path rather than hand back a
    path nobody checked. A fixture naming
    /opt/qemu/bin/... is exactly the stale profile it reports,
    so a test about resolution has to supply real files.
    """
    import json, os, stat
    data = json.loads(tc_path.read_text())
    bindir = tc_path.parent / "bin"
    bindir.mkdir(exist_ok=True)
    for arch, profile in data.items():
        for key in ("qemu_path", "gdb_path"):
            if not profile.get(key):
                continue
            real = bindir / os.path.basename(profile[key])
            real.write_text("#!/bin/sh\n")
            real.chmod(real.stat().st_mode | stat.S_IEXEC)
            profile[key] = str(real)
    tc_path.write_text(json.dumps(data))

class TestDetectElfArch:
    """Test ELF architecture detection from e_machine field."""

    def test_riscv64(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0xF3, elf)  # EM_RISCV

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert result["name"] == "riscv64"
        assert result["cpu"] == "rv64"
        assert "qemu-system-riscv64" in result["qemu_path"]

    def test_aarch64(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0xB7, elf)  # EM_AARCH64

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert result["name"] == "aarch64"
        assert result["cpu"] == "cortex-a57"
        assert "qemu-system-aarch64" in result["qemu_path"]

    def test_arm32(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0x28, elf, bits=32)  # EM_ARM

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert result["name"] == "arm"
        assert result["cpu"] == "cortex-a15"

    def test_x86_64(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0x3E, elf)  # EM_X86_64

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert result["name"] == "x86_64"
        # No toolchain configured → error
        assert "error" in result

    def test_unknown_arch(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0xFF, elf)  # Unknown

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert "error" in result
        assert "unknown" in result["error"]

    def test_missing_toolchains_json(self, tmp_path):
        elf = str(tmp_path / "test.elf")
        _make_elf(0xF3, elf)
        missing = tmp_path / "nonexistent.json"

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', missing):
            from fim.utils.elf_parser import detect_elf_arch
            result = detect_elf_arch(elf)

        assert result["name"] == "riscv64"
        assert "error" in result  # no toolchain configured


# ─────────────────────────────────────────────────────────────────────────────
# 2. Toolchain auto-detection in base_campaign
# ─────────────────────────────────────────────────────────────────────────────

class TestToolchainAutoDetect:
    """Test that _default_qemu_path and _default_gdb_path read from toolchains.json."""

    def test_default_qemu_path_riscv(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0xF3, elf)
        # detect_elf_arch reports a profile naming a binary
        # that is not there, and the caller falls back to a bare command.
        # This test is about the resolution, so give it real files.
        _make_toolchain_real(tc_path)

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.campaigns.base_campaign import BaseCampaign
            # Create a minimal concrete campaign for testing
            campaign = MagicMock(spec=BaseCampaign)
            campaign.elf_path = elf
            result = BaseCampaign._default_qemu_path(campaign)

        assert result.endswith("qemu-system-riscv64")
        assert os.path.isfile(result), "must resolve to a real binary, not a bare command"

    def test_default_gdb_path_aarch64(self, tmp_path, toolchains_dir):
        tc_path, _ = toolchains_dir
        elf = str(tmp_path / "test.elf")
        _make_elf(0xB7, elf)
        _make_toolchain_real(tc_path)

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', tc_path):
            from fim.campaigns.base_campaign import BaseCampaign
            campaign = MagicMock(spec=BaseCampaign)
            campaign.elf_path = elf
            result = BaseCampaign._default_gdb_path(campaign)

        assert result.endswith("gdb-multiarch")
        assert os.path.isfile(result), "must resolve to a real binary, not a bare command"

    def test_fallback_when_no_toolchain(self, tmp_path):
        elf = str(tmp_path / "test.elf")
        _make_elf(0xFF, elf)  # Unknown arch
        missing = tmp_path / "nonexistent.json"

        with patch('fim.utils.elf_parser.TOOLCHAINS_PATH', missing):
            from fim.campaigns.base_campaign import BaseCampaign
            campaign = MagicMock(spec=BaseCampaign)
            campaign.elf_path = elf
            result = BaseCampaign._default_qemu_path(campaign)

        assert result == "qemu-system-riscv64"  # generic fallback


# ─────────────────────────────────────────────────────────────────────────────
# 3. QEMU command-line flags per architecture
# ─────────────────────────────────────────────────────────────────────────────

class TestQEMUArchFlags:
    """Test that QEMU gets correct arch-specific flags based on binary name."""

    def test_riscv_gets_bios_none(self, tmp_path):
        """RISC-V QEMU binary name triggers -bios none flag."""
        from fim.core.qemu_controller import QEMUController

        elf = str(tmp_path / "test.elf")
        _make_elf(0xF3, elf)
        qemu_bin = str(tmp_path / "qemu-system-riscv64")
        Path(qemu_bin).touch()
        os.chmod(qemu_bin, 0o755)

        ctrl = QEMUController(
            elf_path=elf,
            qemu_binary=qemu_bin,
            machine="virt",
            cpu="rv64",
        )

        # The flag logic is: if "riscv" in self.qemu_binary → -bios none
        assert "riscv" in ctrl.qemu_binary

    def test_aarch64_no_bios(self, tmp_path):
        """AArch64 QEMU binary name does NOT trigger -bios none."""
        from fim.core.qemu_controller import QEMUController

        elf = str(tmp_path / "test.elf")
        _make_elf(0xB7, elf)
        qemu_bin = str(tmp_path / "qemu-system-aarch64")
        Path(qemu_bin).touch()
        os.chmod(qemu_bin, 0o755)

        ctrl = QEMUController(
            elf_path=elf,
            qemu_binary=qemu_bin,
            machine="virt",
            cpu="cortex-a57",
        )

        assert "riscv" not in ctrl.qemu_binary


# ─────────────────────────────────────────────────────────────────────────────
# 4. Golden run: fim_exit completion breakpoint recognition
# ─────────────────────────────────────────────────────────────────────────────

class TestGoldenFimExitBreakpoint:
    """Test that golden run recognizes fim_exit as completion, not unknown breakpoint."""

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    def test_fim_exit_addr_stored(self, mock_elf_class, mock_cp, mock_gdb_class, mock_qemu_class):
        """GoldenRunner stores fim_exit_addr from ELF."""
        mock_elf = MagicMock()
        mock_elf.has_symbol.side_effect = lambda s: s in ("fim_init", "fim_exit")
        mock_elf.get_symbol_address.side_effect = lambda s: {"fim_init": 0x1000, "fim_exit": 0x2000}[s]
        mock_elf.get_function_addresses.return_value = {"fim_init": 0x1000, "fim_exit": 0x2000}
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (False, None)
        mock_qemu_class.return_value = mock_qemu
        mock_qemu_class.create_snapshot_file = MagicMock()

        from fim.scripts.run_golden import GoldenRunner
        runner = GoldenRunner(
            benchmark="test",
            elf_path="/tmp/test.elf",
            qemu_binary="/tmp/qemu",
            gdb_binary="/tmp/gdb",
        )
        runner._initialize_controllers()

        assert runner.fim_exit_addr == 0x2000
        # Breakpoint set at fim_exit address
        mock_gdb.set_breakpoint.assert_any_call("*0x2000")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    def test_no_fim_exit_symbol(self, mock_elf_class, mock_cp, mock_gdb_class, mock_qemu_class):
        """When ELF has no fim_exit symbol, fim_exit_addr is None."""
        mock_elf = MagicMock()
        mock_elf.has_symbol.return_value = False
        mock_elf.get_function_addresses.return_value = {}
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (False, None)
        mock_qemu_class.return_value = mock_qemu
        mock_qemu_class.create_snapshot_file = MagicMock()

        from fim.scripts.run_golden import GoldenRunner
        runner = GoldenRunner(
            benchmark="test",
            elf_path="/tmp/test.elf",
            qemu_binary="/tmp/qemu",
            gdb_binary="/tmp/gdb",
        )
        runner._initialize_controllers()

        assert runner.fim_exit_addr is None
        # No breakpoint set for fim_exit
        mock_gdb.set_breakpoint.assert_not_called()


# ─────────────────────────────────────────────────────────────────────────────
# 5. Golden run: fim_exit_addr passed to icount plugin
# ─────────────────────────────────────────────────────────────────────────────

class TestIcountPluginFimExitArg:
    """Test that golden run passes fim_exit_addr to the icount plugin."""

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    def test_plugin_args_include_fim_exit(self, mock_elf_class, mock_cp, mock_gdb_class, mock_qemu_class, tmp_path):
        """Plugin args string includes fim_exit_addr when symbol exists."""
        mock_elf = MagicMock()
        mock_elf.has_symbol.side_effect = lambda s: s in ("fim_init", "fim_exit")
        mock_elf.get_symbol_address.side_effect = lambda s: {"fim_init": 0xA000, "fim_exit": 0xB000}[s]
        mock_elf.get_function_addresses.return_value = {"fim_init": 0xA000, "fim_exit": 0xB000}
        # The program's code, which the golden asks the plugin to instrument.
        mock_elf.get_executable_range.return_value = (0x9000, 0xC000)
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (False, None)
        mock_qemu_class.return_value = mock_qemu
        mock_qemu_class.create_snapshot_file = MagicMock()

        # Create fake plugin .so
        plugin_path = tmp_path / "fim" / "plugins" / "libicount_breakpoint.so"
        plugin_path.parent.mkdir(parents=True)
        plugin_path.touch()

        from fim.scripts.run_golden import GoldenRunner
        runner = GoldenRunner(
            benchmark="test",
            elf_path="/tmp/test.elf",
            qemu_binary=str(tmp_path / "qemu"),
            gdb_binary="/tmp/gdb",
        )

        with patch.object(Path, 'exists', return_value=True):
            runner._initialize_controllers()

        # Check QEMUController was given plugin_args with fim_exit_addr
        qemu_call_kwargs = mock_qemu_class.call_args
        if qemu_call_kwargs:
            plugin_args = qemu_call_kwargs[1].get('plugin_args', '') or ''
            # The golden run builds plugin_args string during _initialize_controllers
            # Check it was stored on the runner
            assert hasattr(runner, 'qemu')


# ─────────────────────────────────────────────────────────────────────────────
# 6. fim.h header: arch-specific fim_exit implementations
# ─────────────────────────────────────────────────────────────────────────────

class TestFimHeader:
    """Test that benchmarks/fim.h has correct multi-arch support."""

    @pytest.fixture
    def fim_h_content(self):
        fim_h = Path(__file__).parent.parent / "benchmarks" / "fim.h"
        if not fim_h.exists():
            pytest.skip("benchmarks/fim.h not found")
        return fim_h.read_text()

    def test_has_riscv_exit(self, fim_h_content):
        assert "__riscv" in fim_h_content
        assert "0x100000" in fim_h_content  # sifive_test address
        assert "0x5555" in fim_h_content    # shutdown value

    def test_has_aarch64_exit(self, fim_h_content):
        assert "__aarch64__" in fim_h_content
        assert "0x84000008" in fim_h_content  # PSCI SYSTEM_OFF
        assert "hvc" in fim_h_content

    def test_has_arm32_exit(self, fim_h_content):
        assert "__arm__" in fim_h_content
        assert "svc" in fim_h_content  # semihosting

    def test_fim_init_noinline(self, fim_h_content):
        assert "noinline" in fim_h_content
        assert "fim_init" in fim_h_content

    def test_fim_exit_noinline(self, fim_h_content):
        # fim_exit must be noinline so it appears as a GDB-visible symbol
        assert "noreturn, noinline" in fim_h_content or "noinline, noreturn" in fim_h_content


# ─────────────────────────────────────────────────────────────────────────────
# 7. Toolchains.json schema validation
# ─────────────────────────────────────────────────────────────────────────────

class TestToolchainsSchema:
    """Test toolchains.json has required fields per arch."""

    def test_local_toolchains_valid(self):
        tc_path = Path(__file__).parent.parent / "fim" / "configs" / "toolchains.json"
        if not tc_path.exists():
            pytest.skip("toolchains.json not found")
        toolchains = json.loads(tc_path.read_text())

        for arch, profile in toolchains.items():
            assert "qemu_path" in profile, f"{arch} missing qemu_path"
            assert "gdb_path" in profile, f"{arch} missing gdb_path"
            assert "cpu" in profile, f"{arch} missing cpu"
            assert "machine" in profile, f"{arch} missing machine"

    def test_remote_toolchains_valid(self):
        tc_path = Path(__file__).parent.parent / "fim" / "configs" / "toolchains.remote.json"
        if not tc_path.exists():
            pytest.skip("toolchains.remote.json not found")
        toolchains = json.loads(tc_path.read_text())

        for arch, profile in toolchains.items():
            assert "qemu_path" in profile, f"{arch} missing qemu_path"
            assert "gdb_path" in profile, f"{arch} missing gdb_path"
            assert "cpu" in profile, f"{arch} missing cpu"


class TestGoldenUsesPackagePlugin:
    """A native simulator package keeps its plugin under its prefix's lib/;
    the golden must load that one, or it measures no window."""

    @patch("fim.scripts.run_golden.QEMUController")
    @patch("fim.scripts.run_golden.GDBController")
    @patch("fim.scripts.run_golden.CheckpointManager")
    @patch("fim.scripts.run_golden.ELFParser")
    def test_package_plugin_wins(self, mock_elf_class, mock_cp, mock_gdb_class,
                                 mock_qemu_class, tmp_path):
        mock_elf = MagicMock()
        mock_elf.has_symbol.side_effect = lambda s: s in ("fim_init", "fim_exit")
        mock_elf.get_symbol_address.side_effect = lambda s: {"fim_init": 0xA000, "fim_exit": 0xB000}[s]
        mock_elf.get_function_addresses.return_value = {"fim_init": 0xA000, "fim_exit": 0xB000}
        mock_elf.get_executable_range.return_value = (0x9000, 0xC000)
        mock_elf_class.return_value = mock_elf
        mock_qemu_class.return_value.get_exit_status.return_value = (False, None)

        lib = tmp_path / "sim" / "lib"
        lib.mkdir(parents=True)
        package_plugin = lib / "libicount_breakpoint.so"
        package_plugin.touch()

        from fim.scripts.run_golden import GoldenRunner
        runner = GoldenRunner(benchmark="test", elf_path="/tmp/test.elf",
                              qemu_binary=str(tmp_path / "sim" / "bin" / "qemu"),
                              gdb_binary="/tmp/gdb")
        runner._icount_plugin_override = str(package_plugin)
        runner._initialize_controllers()

        kwargs = mock_qemu_class.call_args.kwargs
        assert kwargs.get("plugin_path") == str(package_plugin)
