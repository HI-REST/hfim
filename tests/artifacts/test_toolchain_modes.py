# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The template Toolchain in image mode and in native mode, through the
real template adapter."""
import subprocess

import pytest


def _native_machine(real, monkeypatch, where):
    """A machine that builds natively: ZEPHYR_BASE is a git tree, the xPack
    compiler a binary, both under `where`."""
    base = real.tmp / where
    zephyr = base / "zephyr"
    zephyr.mkdir(parents=True)
    (zephyr / "VERSION").write_text("3.7.0\n")
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z", "PATH": "/usr/bin:/bin"}
    for cmd in (["git", "init", "-q"], ["git", "add", "-A"], ["git", "commit", "-qm", "z"]):
        subprocess.run(cmd, cwd=zephyr, check=True, env=env)
    xpack = base / "xpack" / "bin"
    xpack.mkdir(parents=True)
    (xpack / "riscv-none-elf-gcc").write_text("#!/bin/sh\n# xpack 12.1.0-2\n")
    monkeypatch.setenv("ZEPHYR_BASE", str(zephyr))
    monkeypatch.setenv("XPACK_CC_DIR", str(xpack))


def test_image_and_native_builds_differ(real, monkeypatch):
    image_key = real.keys()["build"]
    _native_machine(real, monkeypatch, "machine-a")
    native = real.svc().record("build", real.request())
    assert native.value_of("toolchain", "build_mode") == "native"
    assert native.key != image_key


def test_same_toolchain_under_other_paths_same_key(real, monkeypatch):
    _native_machine(real, monkeypatch, "machine-a")
    first = real.svc().record("build", real.request())
    _native_machine(real, monkeypatch, "elsewhere/machine-b")
    second = real.svc().record("build", real.request())
    assert first.key == second.key
    assert not any(str(real.tmp) in f.value or str(real.tmp) in f.name
                   for f in second.fingerprints)


def test_native_without_a_toolchain_block_is_refused(real, monkeypatch):
    _native_machine(real, monkeypatch, "machine-a")
    del real.template["toolchain"]["native"]
    real.write_template()
    plan = real.plan()
    assert plan.refused
    assert "toolchain.native" in plan.action("build").verdict.sentence()
