# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Test for the {injection_outdir} placeholder in serial_feeder_cmd.

A serial feeder can write a trajectory CSV for each injection.
For that, pybullet_feeder must receive a different output path on
each injection. The mechanism: _prepare_serial_feeder() expands
the {injection_outdir} placeholder by asking the injection_file_writer
where to dump per-injection artefacts.

These tests only cover the substitution machinery - they don't boot
QEMU, don't connect GDB, don't run gem5. End-to-end validation
happens on the deploy server.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError


class _StubCampaign(BaseCampaign):
    """Bypass abstract method enforcement so we can call _prepare_serial_feeder
    in isolation."""

    def inject_fault(self, *args, **kwargs):  # pragma: no cover - unused
        raise NotImplementedError

    def _select_injection_target(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError

    def select_injection_target(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError


def _make_campaign(tmp_path: Path, feeder_cmd: str) -> _StubCampaign:
    """Build a _StubCampaign with the minimum surface _prepare_serial_feeder
    touches: self.config, self.qemu (PTY accessor), self.logger, and
    self.injection_file_writer (per-injection dir resolution)."""
    campaign = _StubCampaign.__new__(_StubCampaign)
    campaign.config = {"serial_feeder_cmd": feeder_cmd, "elf_path": ""}
    campaign.qemu = MagicMock()
    campaign.qemu.get_serial_pty_path.return_value = "/dev/pts/99"
    campaign.logger = MagicMock()
    campaign._serial_feeder = None
    campaign._feeder_cmd = None

    writer = MagicMock()
    writer._get_injection_dir.side_effect = lambda inj_id: (
        tmp_path / "injections" / f"{inj_id:04d}"
    )
    campaign.injection_file_writer = writer
    return campaign


def test_injection_outdir_substituted_and_dir_created(tmp_path):
    cmd = (
        "/usr/bin/env feeder --pty {pty} "
        "--trajectory-log {injection_outdir}/trajectory.csv"
    )
    campaign = _make_campaign(tmp_path, cmd)

    campaign._prepare_serial_feeder(injection_id=7)

    expected_dir = tmp_path / "injections" / "0007"
    assert expected_dir.is_dir(), "per-injection dir was not created eagerly"
    assert campaign._feeder_cmd == (
        f"/usr/bin/env feeder --pty /dev/pts/99 "
        f"--trajectory-log {expected_dir}/trajectory.csv"
    )


def test_injection_outdir_changes_between_injections(tmp_path):
    """The whole point: two consecutive injections must get distinct paths."""
    cmd = "feeder --pty {pty} --log {injection_outdir}/t.csv"
    campaign = _make_campaign(tmp_path, cmd)

    campaign._prepare_serial_feeder(injection_id=1)
    cmd_1 = campaign._feeder_cmd
    campaign._prepare_serial_feeder(injection_id=2)
    cmd_2 = campaign._feeder_cmd

    assert cmd_1 != cmd_2
    assert "0001/t.csv" in cmd_1
    assert "0002/t.csv" in cmd_2


def test_injection_outdir_without_id_raises(tmp_path):
    cmd = "feeder --pty {pty} --log {injection_outdir}/t.csv"
    campaign = _make_campaign(tmp_path, cmd)

    with pytest.raises(CampaignExecutionError, match="injection_outdir"):
        campaign._prepare_serial_feeder(injection_id=None)


def test_cmd_without_placeholder_still_works(tmp_path):
    """Benchmarks that didn't opt into trajectory logging must still work."""
    cmd = "/usr/bin/env feeder --pty {pty}"
    campaign = _make_campaign(tmp_path, cmd)

    campaign._prepare_serial_feeder(injection_id=3)

    assert campaign._feeder_cmd == "/usr/bin/env feeder --pty /dev/pts/99"
    # No injection dir should be created when the placeholder isn't used.
    assert not (tmp_path / "injections" / "0003").exists()
