# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hfim runs a package's image as it is.

hfim-sim-qemu-xuantie 9.0.2 builds its image for linux/amd64 on every host
(XuanTie's compiler is x86-64 only). Core passes no --platform to `docker run`, and must not: checked on
Docker Desktop 29.1.3 (containerd image store, Apple Silicon), an image built
with `docker build --platform linux/amd64` runs with or without it, but one
built on the arm64 host without the flag is indexed as arm64 whatever its
content (the hfim-sim-gem5 image, an amd64-only base, is one), and
`docker run --platform linux/amd64` then says "Unable to find image
locally" and tries a pull that fails. Without the flag Docker takes the one
platform the image has, and runs an amd64 one emulated.
"""
import re
import subprocess
from pathlib import Path

import fim

FIM = Path(fim.__file__).resolve().parent


def test_no_docker_command_of_core_names_a_platform():
    named = [f"{p.relative_to(FIM.parent)}:{n}" for p in sorted(FIM.rglob("*.py"))
             for n, line in enumerate(p.read_text().splitlines(), 1)
             if re.search(r"""["']--platform""", line)]
    assert named == []


def test_a_package_image_is_asked_for_its_cpus_as_it_is(monkeypatch):
    """The one docker run core makes of a package image outside a campaign
    (`-cpu help`), exactly as the manifest names the image."""
    from fim.core import machine_binding
    machine_binding._cpus_answered.cache_clear()
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "Available CPUs:\n  c906fdv\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    image = "hfim-sim-qemu-xuantie:9.0.2"
    assert machine_binding._cpus_answered("/opt/qemu/bin/qemu-system-riscv64", image) == \
        ("c906fdv",)
    assert calls[-1] == ["docker", "run", "--rm", image, "/opt/qemu/bin/qemu-system-riscv64",
                         "-cpu", "help"]
    machine_binding._cpus_answered.cache_clear()
