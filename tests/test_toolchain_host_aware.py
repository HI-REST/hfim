# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The toolchain config loader is host-aware.

The repo ships toolchains.json (Mac/Homebrew default) plus
toolchains.remote.json (Linux server). The loader must pick the
one whose binary paths actually exist on the running host.

Reading the shipped Mac paths on the server raises FileNotFoundError
on every QEMU campaign.
"""

from __future__ import annotations

import json
import sys

import pytest


pytestmark = pytest.mark.maintainer


def test_loader_prefers_remote_on_linux(tmp_path, monkeypatch):
    """On Linux, when toolchains.remote.json exists, use it."""
    from hfim_server.tcp import fim_server

    default = tmp_path / "toolchains.json"
    remote = tmp_path / "toolchains.remote.json"
    default.write_text(json.dumps({
        "riscv64": {"qemu_path": "/opt/homebrew/bin/qemu-system-riscv64"}
    }))
    remote.write_text(json.dumps({
        "riscv64": {"qemu_path": "/opt/test-qemu/bin/qemu-system-riscv64"}
    }))

    monkeypatch.setattr(fim_server, "TOOLCHAINS_PATH", default)
    monkeypatch.setattr(fim_server, "TOOLCHAINS_REMOTE_PATH", remote)
    monkeypatch.setattr(sys, "platform", "linux")

    tc = fim_server._load_toolchains()
    assert tc["riscv64"]["qemu_path"] == "/opt/test-qemu/bin/qemu-system-riscv64"


def test_loader_uses_default_on_mac(tmp_path, monkeypatch):
    """On Mac, even if remote.json exists, default wins."""
    from hfim_server.tcp import fim_server

    default = tmp_path / "toolchains.json"
    remote = tmp_path / "toolchains.remote.json"
    default.write_text(json.dumps({
        "riscv64": {"qemu_path": "/opt/homebrew/bin/qemu-system-riscv64"}
    }))
    remote.write_text(json.dumps({
        "riscv64": {"qemu_path": "/opt/test-qemu/bin/qemu-system-riscv64"}
    }))

    monkeypatch.setattr(fim_server, "TOOLCHAINS_PATH", default)
    monkeypatch.setattr(fim_server, "TOOLCHAINS_REMOTE_PATH", remote)
    monkeypatch.setattr(sys, "platform", "darwin")

    tc = fim_server._load_toolchains()
    assert tc["riscv64"]["qemu_path"] == "/opt/homebrew/bin/qemu-system-riscv64"


def test_loader_falls_back_to_default_when_remote_missing(tmp_path, monkeypatch):
    """On Linux without toolchains.remote.json, default still loads."""
    from hfim_server.tcp import fim_server

    default = tmp_path / "toolchains.json"
    remote = tmp_path / "toolchains.remote.json"  # NOT created
    default.write_text(json.dumps({
        "riscv64": {"qemu_path": "/some/path"}
    }))

    monkeypatch.setattr(fim_server, "TOOLCHAINS_PATH", default)
    monkeypatch.setattr(fim_server, "TOOLCHAINS_REMOTE_PATH", remote)
    monkeypatch.setattr(sys, "platform", "linux")

    tc = fim_server._load_toolchains()
    assert tc["riscv64"]["qemu_path"] == "/some/path"


def test_loader_empty_dict_when_neither_exists(tmp_path, monkeypatch):
    """No config files at all -> empty dict (not error)."""
    from hfim_server.tcp import fim_server

    default = tmp_path / "no-default.json"
    remote = tmp_path / "no-remote.json"

    monkeypatch.setattr(fim_server, "TOOLCHAINS_PATH", default)
    monkeypatch.setattr(fim_server, "TOOLCHAINS_REMOTE_PATH", remote)
    monkeypatch.setattr(sys, "platform", "linux")

    tc = fim_server._load_toolchains()
    assert tc == {}
