# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit tests for toolchain-profile staleness validation.

Covers validate_toolchain_profile (elf_parser.py), its fold into
detect_elf_arch's error field, and the two silent-fallback call sites in
base_campaign.py (_default_qemu_path/_default_gdb_path), which report the
error instead of hiding it.
"""

import json
import os
import stat
import struct
import tempfile

import pytest

from fim.utils.elf_parser import detect_elf_arch, validate_toolchain_profile


def _make_executable(path):
    with open(path, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


def _make_non_executable(path):
    with open(path, "w") as f:
        f.write("not a binary")
    os.chmod(path, 0o644)


class TestValidateToolchainProfile:
    def test_both_paths_exist_and_executable(self, tmp_path):
        qemu = tmp_path / "qemu-system-riscv64"
        gdb = tmp_path / "gdb"
        _make_executable(str(qemu))
        _make_executable(str(gdb))
        problems = validate_toolchain_profile({
            "qemu_path": str(qemu), "gdb_path": str(gdb),
        })
        assert problems == []

    def test_missing_qemu_path_reported(self, tmp_path):
        gdb = tmp_path / "gdb"
        _make_executable(str(gdb))
        problems = validate_toolchain_profile({
            "qemu_path": str(tmp_path / "does-not-exist"),
            "gdb_path": str(gdb),
        })
        assert len(problems) == 1
        assert "does not exist" in problems[0]
        assert "qemu_path" in problems[0]

    def test_missing_gdb_path_reported(self, tmp_path):
        qemu = tmp_path / "qemu-system-riscv64"
        _make_executable(str(qemu))
        problems = validate_toolchain_profile({
            "qemu_path": str(qemu),
            "gdb_path": str(tmp_path / "does-not-exist"),
        })
        assert len(problems) == 1
        assert "does not exist" in problems[0]
        assert "gdb_path" in problems[0]

    def test_both_missing_reports_both(self, tmp_path):
        problems = validate_toolchain_profile({
            "qemu_path": str(tmp_path / "no-qemu"),
            "gdb_path": str(tmp_path / "no-gdb"),
        })
        assert len(problems) == 2

    def test_non_executable_path_reported(self, tmp_path):
        qemu = tmp_path / "qemu-system-riscv64"
        gdb = tmp_path / "gdb"
        _make_non_executable(str(qemu))
        _make_executable(str(gdb))
        problems = validate_toolchain_profile({
            "qemu_path": str(qemu), "gdb_path": str(gdb),
        })
        assert len(problems) == 1
        assert "not executable" in problems[0]

    def test_missing_keys_are_not_problems(self):
        # A profile with no qemu_path/gdb_path at all (e.g. a partial
        # profile) is not this function's problem to report - absence of
        # a key is a different failure mode (handled by detect_elf_arch's
        # existing "no toolchain configured" branch), not a stale path.
        assert validate_toolchain_profile({}) == []


class TestDetectElfArchFoldsStaleness:
    """detect_elf_arch's `error` key should reflect a stale toolchain
    path even when the arch and toolchain entry are otherwise found."""

    def _write_riscv64_elf(self, path):
        # ELFCLASS64 header is enough: detect_elf_arch only reads the
        # e_machine field at offset 0x12, it never parses sections.
        header = bytearray(20)
        header[0x12:0x14] = struct.pack("<H", 0xF3)  # EM_RISCV
        with open(path, "wb") as f:
            f.write(bytes(header))

    def test_stale_qemu_path_surfaces_in_error(self, tmp_path, monkeypatch):
        elf_path = tmp_path / "test.elf"
        self._write_riscv64_elf(str(elf_path))

        toolchains = tmp_path / "toolchains.json"
        toolchains.write_text(json.dumps({
            "riscv64": {
                "qemu_path": str(tmp_path / "nonexistent-qemu"),
                "gdb_path": str(tmp_path / "nonexistent-gdb"),
                "cpu": "rv64", "machine": "virt",
            }
        }))

        import fim.utils.elf_parser as ep
        monkeypatch.setattr(ep, "TOOLCHAINS_PATH", toolchains)
        monkeypatch.setattr(ep, "TOOLCHAINS_REMOTE_PATH", tmp_path / "does-not-exist.json")

        result = detect_elf_arch(str(elf_path))
        assert result["name"] == "riscv64"
        assert "error" in result
        assert "stale" in result["error"]
        # the profile fields are still returned - callers that don't check
        # `error` get the same shape as before, just with a stale entry.
        assert result["qemu_path"] == str(tmp_path / "nonexistent-qemu")

    def test_configured_commands_resolve_on_path(self, tmp_path, monkeypatch):
        elf = tmp_path / "test.elf"
        self._write_riscv64_elf(elf)
        qemu, gdb = tmp_path / "custom-qemu", tmp_path / "custom-gdb"
        for binary in (qemu, gdb):
            _make_executable(binary)
        config = tmp_path / "operator.json"
        config.write_text(json.dumps({"riscv64": {"qemu_path": qemu.name, "gdb_path": str(gdb)}}))
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setenv("HFIM_TOOLCHAINS", str(config))
        assert detect_elf_arch(elf) == {"name": "riscv64", "qemu_path": str(qemu), "gdb_path": str(gdb)}
        qemu.unlink()
        assert "not found on PATH" in detect_elf_arch(elf)["error"]
        config.unlink()
        assert str(config) in detect_elf_arch(elf)["error"]

    def test_valid_toolchain_has_no_error(self, tmp_path, monkeypatch):
        elf_path = tmp_path / "test.elf"
        self._write_riscv64_elf(str(elf_path))

        qemu = tmp_path / "qemu-system-riscv64"
        gdb = tmp_path / "gdb"
        _make_executable(str(qemu))
        _make_executable(str(gdb))

        toolchains = tmp_path / "toolchains.json"
        toolchains.write_text(json.dumps({
            "riscv64": {
                "qemu_path": str(qemu), "gdb_path": str(gdb),
                "cpu": "rv64", "machine": "virt",
            }
        }))

        import fim.utils.elf_parser as ep
        monkeypatch.setattr(ep, "TOOLCHAINS_PATH", toolchains)
        monkeypatch.setattr(ep, "TOOLCHAINS_REMOTE_PATH", tmp_path / "does-not-exist.json")

        result = detect_elf_arch(str(elf_path))
        assert "error" not in result


def _minimal_campaign_class():
    """BaseCampaign is abstract; a concrete subclass with dummy
    implementations is the established pattern in this test suite (see
    test_base_campaign.py's concrete_campaign_class fixture)."""
    from fim.campaigns.base_campaign import BaseCampaign

    class _MinimalCampaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 0, 0)

        def _select_injection_target(self):
            return ("register", "x10")

    return _MinimalCampaign


class TestBaseCampaignSurfacesStaleness:
    """_default_qemu_path/_default_gdb_path must log the error field
    instead of silently swallowing it."""

    def test_default_qemu_path_logs_stale_toolchain(self, monkeypatch, caplog):
        campaign_cls = _minimal_campaign_class()
        fake_arch = {
            "name": "riscv64",
            "error": "toolchain profile for riscv64 is stale: qemu_path does not exist: /nope",
        }
        monkeypatch.setattr(
            "fim.utils.elf_parser.detect_elf_arch", lambda path: fake_arch
        )

        campaign = campaign_cls.__new__(campaign_cls)
        campaign.elf_path = "irrelevant.elf"
        import logging
        campaign.logger = logging.getLogger("test_fi3")

        with caplog.at_level(logging.WARNING, logger="test_fi3"):
            result = campaign._default_qemu_path()

        assert result == "qemu-system-riscv64"  # fallback still returned
        assert any("stale" in rec.message for rec in caplog.records), (
            "expected the stale-toolchain error to be logged, not swallowed"
        )

    def test_default_gdb_path_logs_stale_toolchain(self, monkeypatch, caplog):
        campaign_cls = _minimal_campaign_class()
        fake_arch = {
            "name": "riscv64",
            "error": "toolchain profile for riscv64 is stale: gdb_path does not exist: /nope",
        }
        monkeypatch.setattr(
            "fim.utils.elf_parser.detect_elf_arch", lambda path: fake_arch
        )

        campaign = campaign_cls.__new__(campaign_cls)
        campaign.elf_path = "irrelevant.elf"
        import logging
        campaign.logger = logging.getLogger("test_fi3_gdb")

        with caplog.at_level(logging.WARNING, logger="test_fi3_gdb"):
            result = campaign._default_gdb_path()

        assert result == "gdb-multiarch"  # fallback still returned
        assert any("stale" in rec.message for rec in caplog.records)

    def test_no_error_no_warning(self, monkeypatch, caplog):
        campaign_cls = _minimal_campaign_class()
        clean_arch = {"name": "riscv64", "qemu_path": "/real/qemu"}
        monkeypatch.setattr(
            "fim.utils.elf_parser.detect_elf_arch", lambda path: clean_arch
        )

        campaign = campaign_cls.__new__(campaign_cls)
        campaign.elf_path = "irrelevant.elf"
        import logging
        campaign.logger = logging.getLogger("test_fi3_clean")

        with caplog.at_level(logging.WARNING, logger="test_fi3_clean"):
            result = campaign._default_qemu_path()

        assert result == "/real/qemu"
        assert len(caplog.records) == 0
