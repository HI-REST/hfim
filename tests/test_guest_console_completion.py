# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A guest whose console is a second UART, and a program that never exits.

An RTOS demo on a firmware-booted SoC prints on its own UART
(guest_uart_serial), not on the firmware's stdio, and never calls
fim_exit. The campaign must see that console as the program's output and
end the run when a completion pattern appears there, instead of resuming
the guest until the timeout.
"""
from __future__ import annotations

import os
import struct
from types import SimpleNamespace

from fim.campaigns.base_campaign import BaseCampaign
from fim.core.qemu_controller import QEMUController


def _write_elf(path, entry=0x08000000):
    ident = b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
    path.write_bytes(ident + struct.pack(
        "<HHIQQQIHHHHHH", 2, 243, 1, entry, 0, 0, 0, 64, 56, 0, 64, 0, 0))
    return path


def _controller(tmp_path, guest="results/guest_uart.log", gdb_port=1234):
    elf = tmp_path / "zephyr.elf"; elf.touch()
    qemu = tmp_path / "qemu-system-riscv64"; qemu.touch()
    hss = _write_elf(tmp_path / "hss.elf")
    return QEMUController(
        elf_path=str(elf), qemu_binary=str(qemu), machine="microchip-icicle-kit",
        num_cores=5, firmware_path=str(hss), guest_uart_serial=guest,
        gdb_port=gdb_port, qmp_port=gdb_port + 1, working_dir=str(tmp_path))


class TestGuestConsoleIsOutput:
    def test_guest_console_is_appended(self, tmp_path):
        c = _controller(tmp_path)
        c._uart_output = ["HSS boot\n"]
        os.makedirs(os.path.dirname(c._guest_console_path), exist_ok=True)
        with open(c._guest_console_path, "w") as fh:
            fh.write("All 16 threads executed\n")
        out = c.get_uart_output(wait_time=0)
        assert out.startswith("HSS boot\n")
        assert "All 16 threads executed" in out

    def test_missing_guest_console_is_not_an_error(self, tmp_path):
        c = _controller(tmp_path)
        c._uart_output = ["HSS boot\n"]
        assert c.get_uart_output(wait_time=0) == "HSS boot\n"

    def test_each_instance_writes_its_own_console(self, tmp_path):
        a = _controller(tmp_path, gdb_port=40001)
        b = _controller(tmp_path, gdb_port=40002)
        assert a._guest_console_path != b._guest_console_path
        assert os.path.isabs(a._guest_console_path)
        assert a._guest_console_path.startswith(str(tmp_path / "results" / "guest_uart."))
        cmd = a._build_firmware_boot_command()
        assert f"file,id=fim_guest_uart,path={a._guest_console_path}" in cmd

    def test_stop_keeps_the_console_and_removes_the_file(self, tmp_path):
        c = _controller(tmp_path)
        os.makedirs(os.path.dirname(c._guest_console_path), exist_ok=True)
        with open(c._guest_console_path, "w") as fh:
            fh.write("RESULT: OK\n")
        c.stop()
        assert not os.path.exists(c._guest_console_path)
        assert "RESULT: OK" in c.get_uart_output(wait_time=0)


def _campaign(**config):
    from fim.core.classifier_view import classifier_spec
    return SimpleNamespace(config=config, classification=classifier_spec(config))


class TestCompletionPatterns:
    def test_explicit_patterns_need_no_observables(self):
        c = _campaign(completion_patterns=["RESULT: OK"])
        assert BaseCampaign._get_completion_patterns(c) == ["RESULT: OK"]

    def test_nothing_configured_means_no_patterns(self):
        assert BaseCampaign._get_completion_patterns(_campaign()) is None

    def test_observables_keep_the_default_patterns(self):
        c = _campaign(observable_outputs={"variables": []})
        assert BaseCampaign._get_completion_patterns(c) == ["VERIFICATION PASSED", "MISMATCH"]


class TestEndedByOutput:
    def test_pattern_without_observables_ends_the_run(self):
        c = _campaign(completion_patterns=["RESULT: OK"])
        assert BaseCampaign._ended_by_output(c, ["RESULT: OK"], None, False)

    def test_observables_still_resume_to_capture_and_exit(self):
        c = _campaign(completion_patterns=["X"], observable_outputs={"variables": []})
        assert not BaseCampaign._ended_by_output(c, ["X"], None, False)

    def test_timeout_or_exit_is_not_a_completion(self):
        c = _campaign(completion_patterns=["X"])
        assert not BaseCampaign._ended_by_output(c, ["X"], None, True)
        assert not BaseCampaign._ended_by_output(c, ["X"], 0, False)
        assert not BaseCampaign._ended_by_output(c, None, None, False)


class TestSdCardIsReadOnlyForTheRun:
    def test_sd_image_attached_as_snapshot(self, tmp_path):
        img = tmp_path / "sd.img"; img.write_bytes(bytes(512))
        c = _controller(tmp_path)
        c.sd_image_path = str(img)
        cmd = c._build_firmware_boot_command()
        drive = cmd[cmd.index("-drive") + 1]
        assert drive.endswith("format=raw,snapshot=on")


class TestSnapshotStaysOutOfTheSdOverlay:
    """Found live on PolarFire (LIVE-3 rerun): HMP savevm also wrote the
    snapshot into the SD card's snapshot=on overlay, so loadvm in the
    campaign's QEMU (a new overlay) failed with "does not exist in one or
    more devices". On an SD-booted board the snapshot goes into the
    snapshot drive alone, through the QMP snapshot jobs."""

    def _sd_controller(self, tmp_path):
        img = tmp_path / "sd.img"; img.write_bytes(bytes(512))
        c = _controller(tmp_path)
        c.sd_image_path = str(img)
        c.snapshot_file = str(tmp_path / "snapshot.qcow2")
        return c

    def test_snapshot_drive_is_named(self, tmp_path):
        from fim.core.qemu_controller import SNAPSHOT_NODE
        cmd = self._sd_controller(tmp_path)._build_firmware_boot_command()
        drives = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-drive"]
        assert drives[0].endswith("format=raw,snapshot=on")
        assert drives[1].endswith(f"format=qcow2,node-name={SNAPSHOT_NODE}")

    def test_save_and_load_touch_the_snapshot_drive_only(self, tmp_path):
        from fim.core.qemu_controller import SNAPSHOT_NODE
        c = self._sd_controller(tmp_path)
        sent = []

        def qmp(command, arguments=None):
            sent.append((command, arguments))
            if command.startswith("snapshot-"):
                qmp.job = arguments["job-id"]
            if command == "query-jobs":
                return {"return": [{"id": qmp.job, "status": "concluded"}]}
            return {"return": {}}

        c._qmp_command = qmp
        c.savevm("fim_init")
        assert sent[0] == ("snapshot-save", {"job-id": sent[0][1]["job-id"], "tag": "fim_init",
                                             "vmstate": SNAPSHOT_NODE, "devices": [SNAPSHOT_NODE]})
        assert [s[0] for s in sent] == ["snapshot-save", "query-jobs", "job-dismiss"]
        sent.clear()
        c.loadvm("fim_init")
        assert [s[0] for s in sent] == ["snapshot-load", "query-jobs", "job-dismiss"]
        assert sent[0][1]["devices"] == [SNAPSHOT_NODE]

    def test_a_failed_job_is_an_error(self, tmp_path):
        import pytest
        from fim.core.qemu_controller import QMPError
        c = self._sd_controller(tmp_path)

        def qmp(command, arguments=None):
            if command == "query-jobs":
                return {"return": [{"id": qmp.job, "status": "concluded",
                                    "error": "Snapshot 'x' does not exist"}]}
            if command.startswith("snapshot-"):
                qmp.job = arguments["job-id"]
            return {"return": {}}

        c._qmp_command = qmp
        with pytest.raises(QMPError, match="does not exist"):
            c.loadvm("x")

    def test_boards_without_an_sd_card_keep_hmp(self, tmp_path):
        c = _controller(tmp_path)
        c.snapshot_file = str(tmp_path / "snapshot.qcow2")
        sent = []
        c._qmp_command = lambda command, arguments=None: (sent.append((command, arguments)),
                                                         {"return": ""})[1]
        c.savevm("fim_init")
        assert sent == [("human-monitor-command", {"command-line": "savevm fim_init"})]


GOLDEN = ("[0.41] HSS boot\n"
          "\x1b[0mPi value calculated by thread #0: 3141\n"
          "Pi value calculated by thread #1: 3141\n"
          "All 16 threads executed by 4 cores in 20 msec\n")


def _classifier(**kw):
    from fim.analysis.classifier import OutcomeClassifier
    return OutcomeClassifier(golden_output=GOLDEN, **kw)


class TestCrashPatterns:
    def test_fatal_report_beats_the_timeout(self):
        from fim.analysis.classifier import Outcome
        c = _classifier(crash_patterns=["ZEPHYR FATAL ERROR"])
        run = "E: >>> ZEPHYR FATAL ERROR 0: CPU exception on CPU 0\n"
        assert c.classify(True, False, run, None, None) == Outcome.CRASH

    def test_fatal_report_after_correct_output_is_crash(self):
        from fim.analysis.classifier import Outcome
        c = _classifier(crash_patterns=["ZEPHYR FATAL ERROR"])
        run = GOLDEN + "E: >>> ZEPHYR FATAL ERROR 0\n"
        assert c.classify(False, False, run, None, None) == Outcome.CRASH

    def test_no_patterns_keeps_the_timeout(self):
        from fim.analysis.classifier import Outcome
        assert _classifier().classify(True, False, "ZEPHYR FATAL ERROR", None, None) == Outcome.TIMEOUT


class TestKeysThatNowWork:
    def test_injection_timeout_replaces_timeout(self):
        from fim.utils.config import _apply_key_aliases
        assert _apply_key_aliases({"timeout": "auto", "injection_timeout": 45}) == {"timeout": 45}

    def test_live_keys_are_known_for_the_spelling_check(self):
        from fim.utils.config import KNOWN_CONFIG_KEYS
        for k in ("qemu_machine", "qemu_cpu", "qemu_memory", "timer_scale_factor",
                  "breakpoint_kind", "board_spec"):
            assert k in KNOWN_CONFIG_KEYS
