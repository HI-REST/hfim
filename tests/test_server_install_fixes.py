# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server install fixes, offline:
the Golden's ports, the Workspace copy of a Build with links, the Server
Release among the Neutral Provenance entries, and the Debian names of the
cross compilers."""
import json
import os
import stat
from pathlib import Path

from fim.core.artifacts import InputRecord
from fim.core.artifacts.records import InputFingerprint
from fim.core.artifacts.staleness import campaign_machine
from fim.core.artifacts.workspace import WorkspaceArtifactStore


def _runner(tmp_path, **ports):
    from fim.scripts.run_golden import GoldenRunner
    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELF")
    return GoldenRunner(benchmark="app", elf_path=str(elf), output_dir=str(tmp_path / "g"),
                        **ports)


def test_golden_takes_free_ports_by_default(tmp_path):
    """Two Goldens measured at the same time must not collide on 1234/4444:
    the default ports are kernel-assigned free ports."""
    a, b = _runner(tmp_path), _runner(tmp_path)
    a._resolve_ports()
    b._resolve_ports()
    for r in (a, b):
        assert r.gdb_port not in (0, 1234) and r.qmp_port not in (0, 4444)
        assert r.gdb_port != r.qmp_port
    zero = _runner(tmp_path, gdb_port=0, qmp_port=0)
    zero._resolve_ports()
    assert zero.gdb_port > 0 and zero.qmp_port > 0


def test_golden_keeps_ports_a_caller_named(tmp_path):
    r = _runner(tmp_path, gdb_port=23456, qmp_port=23457)
    r._resolve_ports()
    assert (r.gdb_port, r.qmp_port) == (23456, 23457)


def test_a_kept_build_keeps_its_links_even_dangling(tmp_path):
    """A Zephyr build made in its Build Image holds links into the image's
    /opt/zephyr, which dangle on the host. Links are copied as links."""
    run = tmp_path / "run1" / "build" / "app"
    (run / "gen").mkdir(parents=True)
    (run / "app.elf").write_bytes(b"ELF v1")
    os.symlink("/opt/zephyr-not-on-this-host/include", run / "gen" / "include")
    os.symlink("app.elf", run / "same.elf")
    record = InputRecord("build", (InputFingerprint("benchmark_source", "main.c", "v1"),), None)
    ws = WorkspaceArtifactStore(tmp_path / "run1", tmp_path / "ws")
    ws.publish_build_record(run, "template", record)
    kept = ws.keep_build(run, "template", record)
    assert kept is not None
    assert os.readlink(kept / "gen" / "include") == "/opt/zephyr-not-on-this-host/include"
    assert stat.S_ISLNK(os.lstat(kept / "same.elf").st_mode)
    other = tmp_path / "run2" / "build" / "app"
    assert ws.link_build("template", record.key, other)
    assert os.readlink(other / "gen" / "include") == "/opt/zephyr-not-on-this-host/include"
    assert (other / "same.elf").read_bytes() == b"ELF v1"


def test_the_server_release_reaches_the_provenance(monkeypatch):
    monkeypatch.setenv("HFIM_CAMPAIGN_MACHINE", json.dumps({
        "machine": "lab1", "transport": "socket",
        "server_release": "core-1.11.12+src.x+server-1.4.2+py3.13", "other": "dropped"}))
    m = campaign_machine()
    assert m["server_release"] == "core-1.11.12+src.x+server-1.4.2+py3.13"
    assert "other" not in m


def test_debian_cross_compiler_names_are_found(tmp_path, monkeypatch):
    """Debian ships gcc-riscv64-linux-gnu as riscv64-linux-gnu-gcc (the lab server
    Server has only that one); the PATH fallback finds it."""
    from fim.core.artifacts.adapters.sdk import find_compiler
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("riscv64-linux-gnu-gcc", "aarch64-linux-gnu-gcc"):
        p = bindir / name
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("RISCV_CC", raising=False)
    monkeypatch.delenv("AARCH64_CC", raising=False)
    assert find_compiler(None, "riscv64", None) == (bindir / "riscv64-linux-gnu-gcc").resolve()
    assert find_compiler(None, "aarch64", None) == (bindir / "aarch64-linux-gnu-gcc").resolve()
