# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The station's host needs from board.yaml, and the doctor lines that
report them. hfim names each fix; it runs none."""

import os
from pathlib import Path

import pytest

from fim.core import station_host
from fim.core.configuration.sources import read_board
from fim.core.station_host import HostSpecError, Machine, check, host_needs

HARDWARE = {
    "host": {
        "packages": ["openocd", "gdb-multiarch"],
        "usb": ["1514:2008"],
        "groups": ["plugdev", "dialout"],
        "udev_rules": ["station/70-board.rules"],
        "dkms": [{"name": "ftdi_sio", "version": "1", "source": "station/ftdi_sio"}],
    },
    "console": {"kind": "serial", "device": "/dev/serial/by-id/board-if02"},
}


def _machine(**over):
    files = {"/t/station/70-board.rules": b"RULE\n", "/etc/udev/rules.d/70-board.rules": b"RULE\n"}
    base = dict(system=lambda: "Linux", kernel=lambda: "7.2.9-amd64", user=lambda: "rig",
                installed=lambda p: True, groups_of=lambda u: ["rig", "plugdev", "dialout"],
                usb_ids=lambda: ["1d6b:0002", "1514:2008"], read=files.get,
                dkms_installed=lambda n, v, k: True,
                exists=lambda p: p == "/dev/serial/by-id/board-if02")
    base.update(over)
    return Machine(**base)


def test_paths_are_relative_to_board_yaml_and_the_console_comes_from_hardware():
    needs = host_needs(HARDWARE, "/t")
    assert needs.udev_rules == ["/t/station/70-board.rules"]
    assert needs.dkms[0].source == "/t/station/ftdi_sio"
    assert needs.console_device == "/dev/serial/by-id/board-if02"
    assert host_needs({"debug": {}}, "/t") is None


@pytest.mark.parametrize("host, message", [
    ({"pakages": []}, "unknown key hardware.host.pakages"),
    ({"usb": ["1514-2008"]}, "not vendor:product"),
    ({"groups": "plugdev"}, "list of strings"),
    ({"dkms": [{"name": "m"}]}, "needs name, version and source"),
])
def test_a_malformed_host_section_names_the_key(host, message):
    with pytest.raises(HostSpecError, match=message):
        host_needs({"host": host}, "/t")


def test_a_ready_station_reports_every_need_and_no_fix():
    lines = check(host_needs(HARDWARE, "/t"), _machine())
    assert all(line.status == "ok" for line in lines), lines
    whats = [line.what for line in lines]
    # dkms needs itself and the running kernel's headers to build a module
    assert "package linux-headers-7.2.9-amd64" in whats and "package dkms" in whats
    assert "kernel module ftdi_sio 1 (DKMS) for 7.2.9-amd64" in whats
    assert "board: USB 1514:2008 plugged in" in whats


def test_each_missing_need_comes_with_the_command_that_fixes_it():
    lines = check(host_needs(HARDWARE, "/t"), _machine(
        installed=lambda p: p != "openocd" and not p.startswith("linux-headers"),
        dkms_installed=lambda n, v, k: False,
        read={"/t/station/70-board.rules": b"RULE\n"}.get,
        groups_of=lambda u: ["rig"]))
    missing = {line.what: line.fix for line in lines if line.status == "missing"}
    assert missing["packages openocd, linux-headers-7.2.9-amd64"][0] == \
        "sudo apt-get install openocd linux-headers-7.2.9-amd64"
    assert missing["kernel module ftdi_sio 1 (DKMS) for 7.2.9-amd64"][:2] == [
        "sudo dkms add /t/station/ftdi_sio", "sudo dkms install -m ftdi_sio -v 1"]
    assert missing["udev rule /etc/udev/rules.d/70-board.rules"][0] == \
        "sudo install -m 0644 /t/station/70-board.rules /etc/udev/rules.d/"
    assert missing["user rig in group(s) plugdev, dialout"][0] == "sudo usermod -aG plugdev,dialout rig"


def test_a_changed_rule_on_the_machine_is_missing_too():
    lines = check(host_needs(HARDWARE, "/t"), _machine(read={
        "/t/station/70-board.rules": b"RULE v2\n",
        "/etc/udev/rules.d/70-board.rules": b"RULE\n"}.get))
    assert [line.status for line in lines if "udev" in line.what] == ["missing"]


def test_an_unplugged_board_is_a_note_not_a_failure():
    lines = check(host_needs(HARDWARE, "/t"), _machine(usb_ids=lambda: [], exists=lambda p: False))
    board = [line for line in lines if line.what.startswith(("board", "console"))]
    assert [line.status for line in board] == ["note", "note"]
    assert not any(line.status == "missing" for line in lines)


def test_without_dpkg_the_packages_are_named_not_checked():
    lines = check(host_needs(HARDWARE, "/t"), _machine(installed=lambda p: None))
    assert lines[0].status == "note" and "openocd gdb-multiarch dkms" in lines[0].what


def test_doctor_prints_the_station_section_from_the_template(tmp_path, capsys, monkeypatch):
    import fim.core.station_host as sh
    from fim.cli import _doctor_station
    (tmp_path / "hfim.yaml").write_text("template: t\nboard: board.yaml\n")
    debug = "hardware:\n  debug: {host: 127.0.0.1, port: 3333, threads: [1]}\n"
    (tmp_path / "board.yaml").write_text(debug + "  host:\n    groups: [nosuchgroup-hw7]\n")
    monkeypatch.setattr(sh, "Machine", lambda: _machine(groups_of=lambda u: ["rig"]))
    assert _doctor_station(tmp_path / "board.yaml") is False
    out = capsys.readouterr().out
    assert "MISS  user rig in group(s) nosuchgroup-hw7" in out
    assert "sudo usermod -aG nosuchgroup-hw7 rig" in out
    (tmp_path / "board.yaml").write_text(debug)
    read_board.cache_clear()
    assert _doctor_station(tmp_path / "board.yaml") is True


@pytest.mark.parametrize("extra, words", [
    ("  inject: {l2_ecc: 0x02010040}\n", "unknown key hardware.inject"),
    ("  reset: {soft: {method: magic}}\n", "reset.soft"),
    ("", None),
])
@pytest.mark.parametrize("named", [False, True])
def test_doctor_checks_the_hardware_section_as_a_campaign_does(
        tmp_path, capsys, monkeypatch, extra, words, named):
    """A hardware: section no campaign can start with fails doctor, with the
    campaign's own message, and the needs of the machine are still listed."""
    import fim.core.station_host as sh
    from fim.cli import _doctor_station
    (tmp_path / "board.yaml").write_text(
        "hardware:\n  debug: {host: 127.0.0.1, port: 3333, threads: [1]}\n"
        "  host: {groups: [rig]}\n" + extra)
    read_board.cache_clear()
    monkeypatch.setattr(sh, "Machine", lambda: _machine(groups_of=lambda u: ["rig"]))
    assert _doctor_station(tmp_path / "board.yaml", named=named) is (words is None)
    out = capsys.readouterr().out
    assert "what this machine needs" in out
    assert (words in out and "does not start" in out) if words else "does not start" not in out


def test_doctor_passes_a_simulated_board(tmp_path, capsys):
    from fim.cli import _doctor_station
    (tmp_path / "board.yaml").write_text("cpu: {cores: 1}\n")
    read_board.cache_clear()
    assert _doctor_station(tmp_path / "board.yaml") is True and capsys.readouterr().out == ""


def test_a_board_template_needs_no_simulator_and_builds_natively_when_told(tmp_path, monkeypatch):
    from fim.cli import _template_on_board
    (tmp_path / "hfim.yaml").write_text(
        "template: t\nboard: board.yaml\ntoolchain: {image: D, native_when: ZB_HW7}\n")
    (tmp_path / "board.yaml").write_text("hardware:\n  debug: {host: 127.0.0.1}\n")
    monkeypatch.delenv("ZB_HW7", raising=False)
    assert _template_on_board(tmp_path) == (True, False)
    monkeypatch.setenv("ZB_HW7", "/z")
    assert _template_on_board(tmp_path) == (True, True)
    (tmp_path / "board.yaml").write_text("cpu: {cores: 1}\n")
    read_board.cache_clear()
    assert _template_on_board(tmp_path) == (False, True)


def test_the_host_needs_are_neutral_and_the_rest_of_hardware_is_not():
    from fim.core.artifacts.classification import classify
    from fim.core.configuration.schema import Group
    assert classify("hardware.host", "board") is Group.NEUTRAL
    assert classify("hardware.debug", "board") is Group.EXECUTION_SETUP


def test_a_machine_that_is_not_linux_is_told_a_station_is():
    lines = check(host_needs(HARDWARE, "/t"), _machine(system=lambda: "Darwin"))
    assert [line.status for line in lines] == ["note"] and "Linux" in lines[0].what


def test_doctor_board_checks_one_board_file_with_absolute_fix_paths(tmp_path, capsys, monkeypatch):
    import fim.core.station_host as sh
    from fim.cli import _doctor_station
    (tmp_path / "70-x.rules").write_text("RULE\n")
    (tmp_path / "board.yaml").write_text("hardware:\n  host:\n    udev_rules: [70-x.rules]\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sh, "Machine", lambda: _machine(read={str(tmp_path / "70-x.rules"): b"RULE\n"}.get))
    assert _doctor_station(Path("board.yaml"), named=True) is False
    assert f"sudo install -m 0644 {tmp_path / '70-x.rules'} /etc/udev/rules.d/" in capsys.readouterr().out


def test_a_uid_without_an_account_is_named_by_number_and_checked_by_its_own_groups(monkeypatch):
    # A container started as the caller's uid has no passwd entry for it.
    import grp, pwd
    def missing(*_):
        raise KeyError("uid not found")
    monkeypatch.setattr(pwd, "getpwuid", missing)
    monkeypatch.setattr(pwd, "getpwnam", missing)
    monkeypatch.setattr(grp, "getgrgid", missing)
    monkeypatch.setattr(os, "getuid", lambda: 1001)
    monkeypatch.setattr(os, "getgid", lambda: 1001)
    monkeypatch.setattr(os, "getgroups", lambda: [46])
    assert station_host._user() == "1001"
    assert station_host._groups_of("1001") == ["46", "1001"]
