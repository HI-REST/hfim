# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""QEMUController firmware-boot command for the PolarFire U54
campaign path (offline).

When a campaign config carries `firmware_path` (the patched HSS ELF), the
QEMUController must boot the SoC via the firmware (which launches the payload
embedded in it on the U54s) instead of `-kernel <elf>`. These are pure
command-vector tests: no QEMU is launched.

Assertions:
  firmware cmd - firmware_path -> `-machine <soc> -bios none
                        -device loader,file=<HSS>` + one DDR loader per hart,
                        NO -kernel, plus -smp for a multi-hart SoC.
  virt unchanged - firmware_path=None yields the plain virt
                        command (backend parity: -kernel elf, -cpu, no loader).
"""
from __future__ import annotations

import struct

import pytest

from fim.core.qemu_controller import QEMUController, qemu_kwargs_from_config


def write_elf(path, entry):
    """Header-only RV64 ELF: enough for e_entry to be read."""
    ident = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    path.write_bytes(ident + struct.pack(
        "<HHIQQQIHHHHHH", 2, 243, 1, entry, 0, 0, 0, 64, 56, 0, 64, 0, 0))
    return path


@pytest.fixture
def files(tmp_path):
    elf = tmp_path / "u54_payload.elf"; elf.touch()
    qemu = tmp_path / "qemu-system-riscv64"; qemu.touch()
    # The baremetal template's HSS links at DDR.
    hss = write_elf(tmp_path / "hss-l2scratch.elf", 0x80000000)
    return elf, qemu, hss


class TestFirmwareBootCommand:
    def test_firmware_boot_uses_loader_not_kernel(self, files):
        elf, qemu, hss = files
        c = QEMUController(
            elf_path=str(elf), qemu_binary=str(qemu),
            machine="microchip-icicle-kit", num_cores=5,
            firmware_path=str(hss),
        )
        cmd = c._build_qemu_command()
        joined = " ".join(cmd)
        # Boots the firmware, not the payload ELF.
        assert "-machine" in cmd and "microchip-icicle-kit" in cmd
        assert "-bios" in cmd and "none" in cmd
        assert f"loader,file={hss.absolute()}" in cmd
        assert "-kernel" not in cmd
        # One DDR loader per hart (cpu-num 0..4).
        for n in range(5):
            assert f"loader,addr=0x80000000,cpu-num={n}" in joined
        # -smp for the whole SoC.
        assert "-smp" in cmd and "5" in cmd
        # GDB + QMP exposed, machine starts stopped.
        assert "-S" in cmd
        assert "tcp:127.0.0.1:1234" in cmd
        assert any(a.startswith("tcp:127.0.0.1:4444") for a in cmd)

    def test_firmware_boot_omits_cpu_model(self, files):
        """The heterogeneous SoC defines its own cores; no -cpu override."""
        elf, qemu, hss = files
        c = QEMUController(
            elf_path=str(elf), qemu_binary=str(qemu),
            machine="microchip-icicle-kit", num_cores=5,
            firmware_path=str(hss),
        )
        cmd = c._build_qemu_command()
        assert "-cpu" not in cmd

    def test_missing_firmware_rejected(self, files, tmp_path):
        elf, qemu, _ = files
        with pytest.raises(FileNotFoundError, match="Firmware ELF not found"):
            QEMUController(
                elf_path=str(elf), qemu_binary=str(qemu),
                firmware_path=str(tmp_path / "does_not_exist.elf"),
            )


class TestFirmwareEntry:
    """Where each hart starts comes from the firmware, not a board constant."""

    def _loaders(self, c):
        return [a for a in c._build_qemu_command() if a.startswith("loader,addr=")]

    def _ctl(self, files, hss, **kw):
        elf, qemu, _ = files
        return QEMUController(elf_path=str(elf), qemu_binary=str(qemu),
                              machine="microchip-icicle-kit", num_cores=5,
                              firmware_path=str(hss), **kw)

    def test_entry_read_from_l2lim_linked_hss(self, files, tmp_path):
        """The Zephyr template's HSS links into L2LIM; harts start there."""
        hss = write_elf(tmp_path / "hss-l2lim.elf", 0x08000000)
        assert self._loaders(self._ctl(files, hss)) == [
            f"loader,addr=0x8000000,cpu-num={n}" for n in range(5)]

    def test_scalar_override_beats_elf(self, files):
        c = self._ctl(files, files[2], firmware_entry="0x08000000")
        assert all(a.startswith("loader,addr=0x8000000,") for a in self._loaders(c))

    def test_non_elf_firmware_needs_explicit_entry(self, files, tmp_path):
        raw = tmp_path / "hss.bin"; raw.write_bytes(b"\x00" * 64)
        with pytest.raises(ValueError, match="set firmware_entry"):
            self._ctl(files, raw)
        assert self._loaders(self._ctl(files, raw, firmware_entry=0x08000000))


class TestSharedLaunchConfig:
    def test_golden_and_campaign_read_the_same_keys(self):
        """The machine, RAM and boot path come from config, not defaults."""
        cfg = {"qemu_machine": "microchip-icicle-kit", "qemu_memory": "2G",
               "num_cores": 5, "firmware_path": "hss.elf",
               "firmware_entry": "0x08000000", "sd_image_path": "sd.img",
               "guest_uart_serial": "uart1.log"}
        kw = qemu_kwargs_from_config(cfg, "virt", "rv64")
        assert kw["machine"] == "microchip-icicle-kit"
        assert kw["memory"] == "2G"
        assert kw["num_cores"] == 5
        assert kw["firmware_entry"] == "0x08000000"
        assert kw["sd_image_path"] == "sd.img"
        assert kw["guest_uart_serial"] == "uart1.log"

    def test_defaults_when_config_is_silent(self):
        kw = qemu_kwargs_from_config({}, "virt", "c906fdv")
        assert (kw["machine"], kw["cpu"], kw["memory"], kw["num_cores"]) == \
            ("virt", "c906fdv", "256M", 1)
        assert kw["firmware_path"] is None


class TestVirtPathUnchanged:
    def test_no_firmware_is_virt_kernel_path(self, files):
        """firmware_path=None -> historical virt -kernel command, unchanged."""
        elf, qemu, _ = files
        # Every launch passes the CPU its QEMU View chose.
        c = QEMUController(elf_path=str(elf), qemu_binary=str(qemu), cpu="c906fdv")
        cmd = c._build_qemu_command()
        assert "-machine" in cmd and "virt" in cmd
        assert "-cpu" in cmd and "c906fdv" in cmd
        assert "-kernel" in cmd
        assert str(elf.absolute()) in cmd
        # No firmware loader in the virt path.
        assert not any("loader,file=" in a for a in cmd)
        assert not any("loader,addr=0x80000000" in a for a in cmd)

    def test_single_core_virt_emits_no_smp(self, files):
        """Backend parity: single-core virt still emits no -smp."""
        elf, qemu, _ = files
        c = QEMUController(elf_path=str(elf), qemu_binary=str(qemu))
        cmd = c._build_qemu_command()
        assert "-smp" not in cmd


class TestBindFirmwareClusters:
    """Golden and campaign bind the second cluster the same way; without
    it continue never resumes the U54s and the firmware boot hangs."""

    def _gdb(self):
        from fim.core.gdb_controller import GDBController
        g = GDBController.__new__(GDBController)
        g.calls = []
        g.select_hart = lambda hart, cluster=0: g.calls.append((hart, cluster))
        return g

    def test_firmware_multicore_binds_the_target_cluster(self):
        g = self._gdb()
        g.bind_firmware_clusters({"firmware_path": "hss.elf", "num_cores": 5,
                                  "target_core": 2, "target_cluster": 1})
        assert g.calls == [(2, 1)]

    def test_single_core_or_no_firmware_is_a_no_op(self):
        g = self._gdb()
        g.bind_firmware_clusters({"firmware_path": "hss.elf", "num_cores": 1})
        g.bind_firmware_clusters({"num_cores": 5})
        assert g.calls == []


class TestExitCodeAtFimExit:
    """On a machine with no exit device the run ends at fim_exit, and the
    exit code is fim_exit's argument, read on the thread stopped there."""

    def _gdb(self, states, a0):
        from fim.core.gdb_controller import GDBController
        g = GDBController.__new__(GDBController)
        g.arch = "riscv64"
        g.selected = []
        g.thread_states = lambda: states
        g._execute_command = lambda cmd: g.selected.append(cmd)
        g.read_register = lambda reg: a0
        return g

    def test_reads_the_argument_on_the_thread_at_fim_exit(self):
        g = self._gdb(["2.1:stopped@0x80000400", "2.3:stopped@0x80000124"], 1)
        assert g.exit_code_at(0x80000124) == 1
        assert g.selected == ["-thread-select 2.3"]

    def test_negative_codes_keep_their_sign(self):
        g = self._gdb(["2.1:stopped@0x80000124"], 0xFFFFFFFF)
        assert g.exit_code_at(0x80000124) == -1

    def test_no_thread_there_means_not_finished(self):
        g = self._gdb(["2.1:stopped@0x80000400", "1.1:running@?"], 0)
        assert g.exit_code_at(0x80000124) is None


class TestExecutableRange:
    """The golden counts only the program's own code on a firmware boot."""

    def test_spans_the_executable_segments(self):
        import glob
        from fim.utils.elf_parser import ELFParser
        elfs = sorted(glob.glob("benchmarks/*/build/*_riscv64.elf"))
        if not elfs:
            import pytest
            pytest.skip("no built riscv64 benchmark ELF in this checkout")
        lo, hi = ELFParser(elfs[0]).get_executable_range()
        assert lo < hi
        assert lo <= ELFParser(elfs[0]).get_entry_point() < hi

    def test_no_segments_means_no_range(self, tmp_path):
        from fim.utils.elf_parser import ELFParser
        assert ELFParser(str(write_elf(tmp_path / "bare.elf", 0x80000000))).get_executable_range() is None


class TestQemuArgs:
    """qemu_args reaches QEMU, on the golden as on each injection."""

    def test_appended_to_the_firmware_boot_command(self, tmp_path):
        from fim.core.qemu_controller import QEMUController, qemu_kwargs_from_config
        elf = tmp_path / "z.elf"; elf.touch()
        qemu = tmp_path / "qemu"; qemu.touch()
        hss = write_elf(tmp_path / "hss.elf", 0x08000000)
        cfg = {"qemu_machine": "microchip-icicle-kit", "num_cores": 5,
               "firmware_path": str(hss), "qemu_args": ["-icount", "shift=auto"]}
        c = QEMUController(elf_path=str(elf), qemu_binary=str(qemu),
                           **qemu_kwargs_from_config(cfg, "virt", "rv64"))
        cmd = c._build_firmware_boot_command()
        assert cmd[-2:] == ["-icount", "shift=auto"]

    def test_qemu_args_reach_the_golden_record(self):
        # qemu_args is Execution Setup, so a change measures a
        # new Golden.
        from fim.core.artifacts import Group, classify
        assert classify("qemu_args") is Group.EXECUTION_SETUP
