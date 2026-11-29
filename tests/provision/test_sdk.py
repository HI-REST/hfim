# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hfim-sdk in the Machine Registry of a native Server."""

import json
import subprocess

import pytest

from fim.provision import EXIT_PREREQUISITES, Refused
from fim.provision.doctor import server_section
from fim.provision.plan import LOCK_PATH
from fim.provision.privilege import RootPrivilege
from fim.provision.sdk import COMMIT_FILE, SdkInstaller, registry_sdks, sdk_dir


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def _sdk_checkout(parent, version="1.0.0"):
    repo = parent / "hfim-sdk"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "manifest.yaml").write_text(f"name: hfim-sdk\nversion: {version}\n")
    (repo / "build.sh").write_text("#!/bin/sh\necho built\n")
    (repo / "build.sh").chmod(0o755)
    (repo / "include").mkdir()
    (repo / "include" / "hfim.h").write_text("void fim_init(void);\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "sdk")
    return repo


def _doctor(box):
    out = []
    ok = server_section(box.host.privilege, box.host.probe, box.host.form,
                        cpu_count=8, out=out.append)
    return ok, out


def test_copy_holds_the_tracked_files_at_head_and_the_commit(tmp_path):
    repo = _sdk_checkout(tmp_path / "src")
    (repo / "untracked.o").write_text("junk")
    (repo / "include" / "hfim.h").write_text("an edit nobody committed\n")
    priv = RootPrivilege(tmp_path / "host")
    inst = SdkInstaller(priv, tmp_path / "src")

    entry = inst.describe()
    assert entry == {"name": "hfim-sdk", "version": "1.0.0", "commit": _git(repo, "rev-parse", "HEAD")}
    assert not inst.installed(entry)
    assert inst.install(entry) == entry
    d = priv.path(sdk_dir("1.0.0"))
    assert (d / "manifest.yaml").is_file() and (d / "build.sh").stat().st_mode & 0o111
    assert (d / "include" / "hfim.h").read_text() == "void fim_init(void);\n"
    assert not (d / "untracked.o").exists() and not (d / ".git").exists()
    assert (d / COMMIT_FILE).read_text().strip() == entry["commit"]
    assert all(not (p.stat().st_mode & 0o022) for p in d.rglob("*"))   # nobody else writes
    assert inst.installed(entry)
    assert registry_sdks(priv) == {"1.0.0": entry["commit"]}
    assert not priv.path(sdk_dir("1.0.0") + ".new").exists()
    (d / "build.sh").unlink()
    assert not inst.installed(entry)


def test_a_new_commit_replaces_the_copy_and_an_older_version_stays(tmp_path):
    repo = _sdk_checkout(tmp_path / "src")
    priv = RootPrivilege(tmp_path / "host")
    inst = SdkInstaller(priv, tmp_path / "src")
    first = inst.install(inst.describe())

    (repo / "README.md").write_text("new\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "readme")
    second = inst.describe()
    assert second["commit"] != first["commit"] and not inst.installed(second)
    inst.install(second)
    assert (priv.path(sdk_dir("1.0.0")) / "README.md").is_file()
    assert registry_sdks(priv) == {"1.0.0": second["commit"]}

    (repo / "manifest.yaml").write_text("name: hfim-sdk\nversion: 1.1.0\n")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "1.1.0")
    third = inst.install(inst.describe())
    assert registry_sdks(priv) == {"1.0.0": second["commit"], "1.1.0": third["commit"]}


def test_no_checkout_is_refused_with_the_clone(tmp_path):
    inst = SdkInstaller(RootPrivilege(tmp_path / "host"), tmp_path / "src")
    with pytest.raises(Refused) as exc:
        inst.describe()
    assert exc.value.code == EXIT_PREREQUISITES
    assert exc.value.fix == f"git clone https://github.com/HI-REST/hfim-sdk.git {tmp_path / 'src' / 'hfim-sdk'}"


def test_install_copies_once_and_the_lock_names_it(box):
    assert box.install("native") == 0, box.text
    assert box.sdk.copies == [box.sdk.entry]
    assert json.loads(box.p(LOCK_PATH).read_text())["sdk"] == box.sdk.entry
    assert box.plan()["sdk"] is True
    ok, out = _doctor(box)
    assert ok, out
    assert any("hfim-sdk 1.0.0 in the Machine Registry" in line for line in out)

    assert box.install() == 0
    assert box.lines == ["nothing to do"] and len(box.sdk.copies) == 1


def test_update_copies_a_new_commit(box):
    assert box.install("native") == 0
    box.sdk.entry["commit"] = "beef" * 10
    assert box.update() == 0, box.text
    assert box.sdk.copies[-1]["commit"] == "beef" * 10
    assert json.loads(box.p(LOCK_PATH).read_text())["sdk"]["commit"] == "beef" * 10


def test_a_missing_copy_is_reported_and_installed_again(box):
    assert box.install("native") == 0
    box.p(sdk_dir("1.0.0") + "/" + COMMIT_FILE).unlink()
    ok, out = _doctor(box)
    assert not ok
    assert any("is not the copy of c0ffeec0ffee the Server Lock names" in line for line in out)
    assert box.install() == 0
    assert len(box.sdk.copies) == 2 and _doctor(box)[0]


def test_sdk_false_installs_none_and_doctor_asks_for_none(box):
    assert box.install("native") == 0
    box.p(sdk_dir("1.0.0")).joinpath(COMMIT_FILE).unlink()
    box.edit_plan(sdk=False)
    assert box.install() == 0
    assert len(box.sdk.copies) == 1
    ok, out = _doctor(box)
    assert ok, out
    assert not any("hfim-sdk" in line for line in out)


def test_sdk_must_be_a_boolean(box):
    assert box.install("native") == 0
    box.edit_plan(sdk="yes")
    assert box.install() != 0
    assert "sdk" in box.text and "is not true or false" in box.text
