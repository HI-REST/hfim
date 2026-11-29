# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One repository root, one path base.

The Resolver makes every path Setting absolute against the repository root
found from the campaign file, and the digest writes those paths relative to
it. The configuration, its digest and the Build Record then do not depend
on the working directory `hfim run` is started from, nor on where the
repository lives.
"""
import os
import shutil
from pathlib import Path

import pytest

from fim.core.configuration.resolver import resolve

FIXTURE = Path(__file__).resolve().parents[1] / "configuration" / "fixtures" / "resolution_repo"


@pytest.fixture
def two_roots(tmp_path, monkeypatch):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    a, b = tmp_path / "alice" / "repo", tmp_path / "bob" / "work" / "repo"
    shutil.copytree(FIXTURE, a)
    shutil.copytree(FIXTURE, b)
    return a, b


def _from(cwd: Path, campaign: Path):
    old = os.getcwd()
    os.chdir(cwd)
    try:
        return resolve(str(campaign))
    finally:
        os.chdir(old)


def test_the_working_directory_changes_nothing(two_roots, tmp_path):
    a, _ = two_roots
    campaign = a / "campaigns" / "firmware.yaml"
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    configs = [_from(d, campaign) for d in (a, a / "campaigns", outside)]
    assert len({c.digest for c in configs}) == 1
    assert len({c["output_dir"] for c in configs}) == 1
    assert configs[0]["output_dir"] == str((a / "results").resolve())
    assert configs[0]["firmware_path"] == str((a / "build" / "hss.elf").resolve())


def test_the_same_repository_in_two_places_has_one_digest(two_roots):
    a, b = two_roots
    ra = _from(a, a / "campaigns" / "register.yaml")
    rb = _from(b, b / "campaigns" / "register.yaml")
    assert ra["board_spec"] != rb["board_spec"]
    assert ra.digest == rb.digest


def test_a_bare_executable_name_stays_a_name(two_roots):
    a, _ = two_roots
    (a / "campaigns" / "q.yaml").write_text(
        (a / "campaigns" / "register.yaml").read_text() + "qemu_path: qemu-system-riscv64\n")
    assert _from(a, a / "campaigns" / "q.yaml")["qemu_path"] == "qemu-system-riscv64"


def test_the_build_record_does_not_depend_on_the_working_directory(sdk, tmp_path):
    sdk.write_sdk("1.2.0")
    sdk.campaign(build_optflag="O2")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    keys = set()
    for cwd in (sdk.root, sdk.root / "campaigns", outside):
        os.chdir(cwd)
        keys.add(sdk.svc().record("build", sdk.request()).key)
    os.chdir(sdk.root)
    assert len(keys) == 1
