# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A board states what it needs in its template's board.yaml; the core
applies it and assumes nothing. Undeclared, firmware_path keeps the
behaviour the core used to infer from it."""
import warnings

import pytest

from fim.utils import board
from fim.utils.board import find_board_spec


def _template(tmp_path, board_yaml):
    (tmp_path / "hfim.yaml").write_text("template: t\nboard: board.yaml\n")
    (tmp_path / "board.yaml").write_text(board_yaml)
    (tmp_path / "campaigns").mkdir()
    cfg = tmp_path / "campaigns" / "c.yaml"
    cfg.write_text("benchmark: b\n")
    return str(cfg), str((tmp_path / "board.yaml").resolve())


def test_board_yaml_found_through_hfim_yaml(tmp_path):
    cfg, spec = _template(tmp_path, "cpu: {clusters: 2}\n")
    assert find_board_spec(cfg) == spec


def test_declared_properties_win(tmp_path):
    _, spec = _template(tmp_path, (
        "cpu: {clusters: 1}\n"
        "emulation: {exit_device: none, boot_seconds: 45, timing: icount, icount_shift: 1}\n"))
    cfg = {"board_spec": spec, "firmware_path": "hss.elf", "num_cores": 5}
    assert board.clusters(cfg) == 1 and not board.multi_cluster(cfg)
    assert not board.has_exit_device(cfg)
    assert board.boot_seconds(cfg) == 45
    assert board.icount_args(cfg) == ["-icount", "shift=1,align=off,sleep=off"]


def test_shift_from_clock_hz(tmp_path):
    _, spec = _template(tmp_path, "cpu: {clock_hz: 600000000}\nemulation: {timing: icount}\n")
    assert board.icount_args({"board_spec": spec}) == ["-icount", "shift=1,align=off,sleep=off"]


def test_nothing_declared_changes_nothing():
    cfg = {"num_cores": 1}
    assert board.clusters(cfg) == 1 and board.has_exit_device(cfg)
    assert board.icount_args(cfg) == [] and board.boot_seconds(cfg) is None


def test_undeclared_firmware_boot_keeps_the_old_inference():
    board._LEGACY_WARNED = False
    cfg = {"firmware_path": "hss.elf", "num_cores": 5}
    with pytest.warns(UserWarning, match="board.yaml does not declare"):
        assert board.multi_cluster(cfg)
    with warnings.catch_warnings():
        warnings.simplefilter("error")      # warned once per process
        assert not board.has_exit_device(cfg)


def test_board_clock_reaches_qemu_and_the_golden_record(tmp_path):
    from fim.core.artifacts import Group, classify
    from fim.core.qemu_controller import qemu_kwargs_from_config
    _, spec = _template(tmp_path, "emulation: {timing: icount, icount_shift: 0}\n")
    cfg = {"board_spec": spec}
    assert qemu_kwargs_from_config(cfg, "virt", "rv64")["extra_args"] == [
        "-icount", "shift=0,align=off,sleep=off"]
    for prop in ("emulation.timing", "emulation.icount_shift"):
        assert classify(prop, "board") is Group.EXECUTION_SETUP   # row E7
    own = dict(cfg, qemu_args=["-icount", "shift=3"])
    assert qemu_kwargs_from_config(own, "virt", "rv64")["extra_args"] == ["-icount", "shift=3"]


def test_required_qemu_patches_are_checked_against_the_package(tmp_path):
    _, spec = _template(tmp_path, "emulation: {requires_qemu_patches: [sdhci-v4-sdma]}\n")
    cfg = {"board_spec": spec}
    ok = {"name": "hfim-sim-qemu", "version": "9.2.3", "qemu_patches": ["sdhci-v4-sdma"]}
    assert board.check_qemu_patches(cfg, ok) is None
    old = {"name": "hfim-sim-qemu", "version": "9.2.3"}
    # A fix arrives with a release, not with a rebuild of the same tag:
    # the refusal names the commands that install one.
    with pytest.raises(ValueError) as refused:
        board.check_qemu_patches(cfg, old)
    said = str(refused.value)
    assert "sdhci-v4-sdma" in said and "hfim template update" in said
    assert "`hfim sim install hfim-sim-qemu`" in said and "--rebuild" not in said
    assert "cannot be checked" in board.check_qemu_patches(cfg, None)


def test_a_board_that_needs_nothing_is_not_checked():
    assert board.check_qemu_patches({}, None) is None
    assert board.check_qemu_patches({}, {"name": "x", "version": "1"}) is None
