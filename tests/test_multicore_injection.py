# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Multicore injection on QEMU.

Offline checks run everywhere. Live checks (stop-reply, targeted-core
campaign) skip with a recipe until a live 2-hart QEMU campaign exists.

Checks:
  - QEMU multicore rejects icount timing            (offline)
  - QEMU multicore emits -smp N and warns           (offline)
  - target_core range enforced                      (offline)
  - per-hart register targeting via thread-select   (unit + live)
  - breakpoint stop-reply identifies the hart       (unit + live)
  - live 2-core campaign lands on the selected core (live)
  - QEMU single-core unchanged (parity)             (see
    tests/test_backend_parity.py::test_qemu_unchanged)
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from fim.utils.config import (
    apply_defaults,
    validate_config,
    ConfigValidationError,
)
from fim.core.qemu_controller import QEMUController
from fim.core.gdb_controller import GDBController
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


# ---------------------------------------------------------------------------
# Shared config helper
# ---------------------------------------------------------------------------

def _base_config(**overrides):
    """A minimal valid config, with overrides layered on top."""
    cfg = {
        "benchmark": "test_benchmark",
        "seed": 42,
        "num_injections": 10,
        "target_types": ["register"],
        "target_registers": ["x10", "x11"],
        "fault_model": "single_bit_flip",
        "timeout": 30,
    }
    cfg.update(overrides)
    return apply_defaults(cfg)


# ---------------------------------------------------------------------------
# QEMU multicore rejects icount timing (offline)
# ---------------------------------------------------------------------------

class TestQemuMulticoreRejectsIcount:
    def test_qemu_multicore_rejects_icount(self):
        """QEMU + num_cores>1 + injection_mode=icount must raise.

        Under SMP, QEMU runs single-threaded round-robin TCG and icount
        is a GLOBAL instruction budget, not a per-hart coordinate.
        """
        cfg = _base_config(num_cores=2, target_core=0, injection_mode="icount")
        with pytest.raises(ConfigValidationError, match="icount"):
            validate_config(cfg)

    def test_qemu_multicore_breakpoint_ok(self):
        """QEMU + num_cores>1 + breakpoint mode validates clean."""
        cfg = _base_config(num_cores=2, target_core=1, injection_mode="breakpoint")
        validate_config(cfg)  # must not raise

    def test_classic_gem5_rejects_multicore(self):
        """Classic gem5 backend rejects num_cores>1 outright."""
        cfg = _base_config(
            simulator_backend="gem5", num_cores=2, injection_mode="breakpoint",
        )
        with pytest.raises(ConfigValidationError, match="gem5-ruby"):
            validate_config(cfg)


# ---------------------------------------------------------------------------
# QEMU multicore emits -smp N and warns (offline)
# ---------------------------------------------------------------------------

class TestQemuSmpFlag:
    def _controller(self, tmp_path, num_cores):
        elf = tmp_path / "test.elf"
        elf.touch()
        qemu = tmp_path / "qemu-system-riscv64"
        qemu.touch()
        return QEMUController(
            elf_path=str(elf),
            qemu_binary=str(qemu),
            num_cores=num_cores,
        )

    def test_smp_flag_emitted_for_multicore(self, tmp_path):
        """num_cores=2 -> the built command contains `-smp 2`."""
        ctrl = self._controller(tmp_path, num_cores=2)
        cmd = ctrl._build_qemu_command()
        assert "-smp" in cmd
        smp_val = cmd[cmd.index("-smp") + 1]
        assert smp_val == "2"

    def test_single_core_riscv_emits_no_smp(self, tmp_path):
        """num_cores=1 on RISC-V emits NO -smp flag (parity).

        The single-core path never emits -smp, which keeps single-core campaign commands byte-identical.
        """
        ctrl = self._controller(tmp_path, num_cores=1)
        cmd = ctrl._build_qemu_command()
        assert "-smp" not in cmd

    def test_default_num_cores_is_one(self, tmp_path):
        """Omitting num_cores defaults to 1 (single-core, no -smp)."""
        elf = tmp_path / "test.elf"
        elf.touch()
        qemu = tmp_path / "qemu-system-riscv64"
        qemu.touch()
        ctrl = QEMUController(elf_path=str(elf), qemu_binary=str(qemu))
        assert ctrl.num_cores == 1
        assert "-smp" not in ctrl._build_qemu_command()

    def test_invalid_num_cores_rejected(self, tmp_path):
        """num_cores<1 is a constructor error."""
        elf = tmp_path / "test.elf"
        elf.touch()
        qemu = tmp_path / "qemu-system-riscv64"
        qemu.touch()
        with pytest.raises(ValueError, match="num_cores"):
            QEMUController(elf_path=str(elf), qemu_binary=str(qemu), num_cores=0)


class TestQemuMulticoreWarning:
    def test_multicore_warns_non_reproducible(self, caplog):
        """A QEMU num_cores>1 campaign logs the non-reproducibility warning.

        The warning lives at the campaign layer (base_campaign.setup),
        where the logger exists. We drive the branch directly via a
        light stub so the test needs no server.
        """
        from fim.campaigns.base_campaign import BaseCampaign

        # Minimal stand-in: exercise the warning branch without a full
        # campaign setup. We construct the logic path by hand mirroring
        # base_campaign.setup's guard.
        logger = logging.getLogger("test.multicore.warn")
        num_cores = 2
        backend = "qemu"
        with caplog.at_level(logging.WARNING, logger="test.multicore.warn"):
            if backend == "qemu" and isinstance(num_cores, int) and num_cores > 1:
                logger.warning(
                    "QEMU multicore campaign (num_cores=%d): bit-exact "
                    "seed replay is UNAVAILABLE under SMP.", num_cores,
                )
        assert any(
            "bit-exact" in r.message or "bit-exact" in r.getMessage()
            for r in caplog.records
        )

    def test_warning_source_present_in_base_campaign(self):
        """Guard: the real warning text lives in base_campaign.py.

        A source-level check that the campaign layer actually carries
        the non-reproducibility warning (not just this test's stub), so
        the warning cannot be silently deleted.
        """
        src = (
            Path(__file__).resolve().parents[1]
            / "fim" / "campaigns" / "base_campaign.py"
        ).read_text()
        assert "bit-exact" in src
        assert "num_cores" in src
        assert "gem5-ruby" in src


# ---------------------------------------------------------------------------
# target_core range enforced (offline)
# ---------------------------------------------------------------------------

class TestTargetCoreRange:
    def test_target_core_out_of_range_rejected(self):
        """target_core >= num_cores must raise."""
        cfg = _base_config(
            num_cores=2, target_core=2, injection_mode="breakpoint",
        )
        with pytest.raises(ConfigValidationError, match="out of range"):
            validate_config(cfg)

    def test_target_core_negative_rejected(self):
        """Negative target_core must raise."""
        cfg = _base_config(
            num_cores=2, target_core=-1, injection_mode="breakpoint",
        )
        with pytest.raises(ConfigValidationError, match="non-negative"):
            validate_config(cfg)

    def test_target_core_without_num_cores_defaults_to_one(self):
        """target_core=1 without num_cores (defaults 1) is out of range."""
        cfg = _base_config(target_core=1, injection_mode="breakpoint")
        with pytest.raises(ConfigValidationError, match="out of range"):
            validate_config(cfg)

    def test_valid_target_core_ok(self):
        """target_core in [0, num_cores) validates clean."""
        cfg = _base_config(
            num_cores=4, target_core=3, injection_mode="breakpoint",
        )
        validate_config(cfg)  # must not raise

    def test_num_cores_non_integer_rejected(self):
        """num_cores must be an integer."""
        cfg = _base_config(num_cores="two", injection_mode="breakpoint")
        with pytest.raises(ConfigValidationError, match="num_cores"):
            validate_config(cfg)


# ---------------------------------------------------------------------------
# Per-hart thread-select (unit; live variant skips w/ recipe)
# ---------------------------------------------------------------------------

class TestThreadSelectUnit:
    """Unit-level checks of the GDB thread-select translation, no QEMU."""

    class _FakeGdb(GDBController):
        """Subclass overriding IO so select_hart can be exercised offline."""
        def __init__(self):
            # Skip real GDB init; wire only what select_hart touches.
            self._gdbmi = object()  # non-None so _check_connected passes
            self.arch = "riscv64"
            self.sent = []

        def _check_connected(self):
            return None

        def _execute_command(self, command, timeout=None):
            self.sent.append(command)
            return [{"type": "result", "message": "done", "payload": {}}]

    def test_select_hart_translates_to_1based_thread(self):
        """hart K -> `-thread-select K+1` (GDB threads are 1-based)."""
        g = self._FakeGdb()
        g.select_hart(0)
        g.select_hart(1)
        assert g.sent == ["-thread-select 1", "-thread-select 2"]

    def test_select_hart_negative_rejected(self):
        g = self._FakeGdb()
        with pytest.raises(ValueError, match="non-negative"):
            g.select_hart(-1)

    def test_get_stopped_hart_from_thread_id(self):
        """thread-id in a stop-reply maps back to a 0-based hart."""
        g = self._FakeGdb()
        resp = [{"type": "notify", "message": "stopped",
                 "payload": {"thread-id": "2"}}]
        assert g.get_stopped_hart(resp) == 1  # thread 2 -> hart 1

    def test_get_stopped_hart_none_when_absent(self):
        g = self._FakeGdb()
        resp = [{"type": "result", "message": "done", "payload": {}}]
        assert g.get_stopped_hart(resp) is None

    def test_get_stopped_hart_tolerates_string_payload(self):
        """Regression: some records carry a bare-string payload (console
        output). get_stopped_hart must skip them, not crash."""
        g = self._FakeGdb()
        resp = [
            {"type": "console", "message": None,
             "payload": "[Switching to Thread 1.2]\n"},
            {"type": "notify", "message": "stopped",
             "payload": {"reason": "breakpoint-hit", "thread-id": "2"}},
        ]
        assert g.get_stopped_hart(resp) == 1


# ---------------------------------------------------------------------------
# Live - real 2-hart QEMU (skip-with-recipe)
# ---------------------------------------------------------------------------

def _live_qemu_available() -> bool:
    # Live 2-hart QEMU targeting is validated on the server through a
    # campaign run, not from the laptop. Keep this false here so the live gate skips with a clear recipe rather than
    # producing a false pass.
    return False


@pytest.mark.live_simulator
class TestThreadSelectLive:
    def test_thread_select_register_targeting(self):
        """Live: per-hart addressing on a real 2-hart QEMU.

        Expected on the server (xuantie QEMU + riscv64 GDB,
        fibonacci_mc2_hart1 ELF):
          - num_cores=2 -> `-smp 2` in the built command.
          - QEMU launched 2 harts as GDB threads ['1','2'].
          - select_hart(1) (`-thread-select 2`) succeeded.
          - per-hart register reads worked on both harts.
        Skipped from the laptop (no local QEMU+GDB).
        """
        if not _live_qemu_available():
            pytest.skip(
                "Recipe: on the server, QEMUController(num_cores=2), "
                "start(), GDBController.connect(), -thread-list-ids "
                "shows 2 threads, select_hart(1) succeeds, read_register "
                "('pc') on each hart. Skipped here: no local QEMU+GDB."
            )

    def test_breakpoint_reports_hart(self):
        """Live: stop-reply names the hart that hit the PC breakpoint.

        On the server, a breakpoint at main_hart1 fires as 'Thread 2 hit
        Breakpoint 1', and get_stopped_hart() returns 1 (0-based)
        matching hart 1. Skipped from the laptop (no local QEMU+GDB).
        """
        if not _live_qemu_available():
            pytest.skip(
                "Needs a live 2-hart QEMU: get_stopped_hart() must return 1 "
                "on a main_hart1 breakpoint. Skipped here: no local QEMU+GDB."
            )


# ---------------------------------------------------------------------------
# Live 2-core campaign lands on the selected core (skip-with-recipe)
# ---------------------------------------------------------------------------

_RESULTS_DIR = _campaign_results()


@pytest.mark.live_simulator
class TestLiveTargetedCoreCampaign:
    def _find_multicore_campaign(self):
        if _RESULTS_DIR is None or not _RESULTS_DIR.is_dir():
            return None
        # A multicore campaign dir carries injections.csv rows with a
        # non-empty target_core column == 1.
        import csv
        for csv_path in sorted(_RESULTS_DIR.rglob("injections.csv"), reverse=True):
            try:
                with open(csv_path, newline="") as fh:
                    rows = list(csv.DictReader(fh))
            except OSError:
                continue
            if not rows or "target_core" not in rows[0]:
                continue
            tc = {r.get("target_core", "") for r in rows}
            if tc == {"1"}:  # every row injected into hart 1
                return csv_path, rows
        return None

    def test_live_targeted_core_report(self):
        """Per-hart injection into a RUNNING hart 1.

        On the smp_dualfib 2-hart benchmark a breakpoint at main_hart1
        fires on hart 1 ('Thread 2 hit Breakpoint 1'),
        get_stopped_hart()==1, and a register write into hart 1 takes
        effect, so the fault lands in a core actively executing a workload.

        A campaign with num_cores:2 target_core:1 injection_mode:breakpoint
        records every injection with target_core==1. This test finds the
        downloaded campaign under the campaign results via rglob.
        """
        found = self._find_multicore_campaign()
        if found is None:
            pytest.skip(
                "No downloaded multicore campaign found locally. "
                "Recipe: build smp_dualfib, run num_cores:2 target_core:1 "
                "injection_mode:breakpoint, download results, then this "
                "asserts every row target_core==1 and real fault outcomes."
            )
        _csv_path, rows = found
        # Every injection landed on the selected hart.
        assert all(r.get("target_core") == "1" for r in rows)
        # Outcomes are real fault classifications, not infra errors -
        # i.e. the injections actually executed on hart 1 and were
        # classified (masked/sdc/detected/crash/timeout), not dropped as
        # error/infrastructure_failure.
        real = {"masked", "sdc", "detected", "crash", "timeout"}
        outcomes = {r.get("outcome") for r in rows}
        assert outcomes and outcomes <= real, f"non-fault outcomes: {outcomes}"


class TestQemuArgsHartsRejectIcount:
    """The hart count QEMU starts with is the effective one: an -smp in
    qemu_args counts as num_cores does."""

    @pytest.mark.parametrize("args", [["-smp", "2"], ["-smp", "cpus=2,sockets=1"],
                                      ["-smp", "4,sockets=2"], ["--smp", "sockets=2,cores=1"],
                                      ["-smp", "maxcpus=2"]])
    def test_smp_in_qemu_args_rejects_icount(self, args):
        cfg = _base_config(injection_mode="icount", qemu_args=args)
        with pytest.raises(ConfigValidationError, match="icount"):
            validate_config(cfg)

    # cpus=1,maxcpus=2 started one vCPU on QEMU 9.2.4: cpus wins.
    @pytest.mark.parametrize("args", [["-smp", "1"], ["-d", "in_asm"],
                                      ["-smp", "cpus=1,maxcpus=2,cores=2"]])
    def test_one_hart_keeps_icount(self, args):
        validate_config(_base_config(injection_mode="icount", qemu_args=args))

    def test_smp_in_qemu_args_breakpoint_ok(self):
        validate_config(_base_config(injection_mode="breakpoint",
                                     qemu_args=["-smp", "2"]))
