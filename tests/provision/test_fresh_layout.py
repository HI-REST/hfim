# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The directory roots of a Server on a new host: created on the first
install, kept through updates, and refused when something else is there."""
import fcntl
import os

import pytest

from fim.provision import EXIT_REFUSED
from fim.provision.fresh_layout import PARENTS
from fim.provision.plan import MACHINE_LOCK, default_plan


def test_a_fresh_install_creates_the_hfim_roots_and_no_other_name(box):
    assert box.install("native", dry_run=True) == 0, box.text
    assert not box.p(MACHINE_LOCK).exists()
    for parent in PARENTS:
        assert f"would create {parent}/hfim" in box.text
        assert not box.p(parent + "/hfim").exists()
    assert box.install("native") == 0, box.text
    for parent in PARENTS:
        root = box.p(parent + "/hfim")
        assert root.is_dir() and not root.is_symlink()
        assert not os.path.lexists(box.p(parent + "/fim"))
    config = box.p("/etc/hfim/server.yaml")
    config_inode = config.stat().st_ino
    assert box.update(core="1.12.0") == 0, box.text
    assert config.stat().st_ino == config_inode
    assert box.p("/etc/hfim/server.lock").is_file()


def test_a_fim_directory_beside_a_root_is_refused_before_anything_changes(box):
    box.p("/opt/fim").mkdir(parents=True)
    assert box.install("native") == EXIT_REFUSED
    assert "another server layout at" in box.text and "/opt/fim" in box.text
    assert not os.path.lexists(box.p("/etc/hfim"))
    assert not box.host.privilege.calls


def test_a_fim_link_to_the_root_is_accepted(box):
    assert box.install("native") == 0, box.text
    os.symlink("hfim", box.p("/srv/fim"))
    assert box.update(core="1.12.0") == 0, box.text


def test_preconfigured_fresh_install_keeps_the_admin_plan(box):
    plan = default_plan("native", "eva", 4).dump().encode()
    box.host.privilege.write("/etc/hfim/server.yaml", plan)
    assert box.install() == 0, box.text
    assert box.p("/etc/hfim/server.yaml").read_bytes() == plan
    assert list(box.plan()["accounts"]) == ["eva"]
    assert box.host.accounts["eva"].enabled


def test_interrupted_first_install_can_retry(box, monkeypatch):
    privilege = box.host.privilege
    mkdir = privilege.mkdir

    def interrupt(path, *a, **k):
        if path == "/srv/hfim":
            raise InterruptedError("interrupted between two roots")
        return mkdir(path, *a, **k)

    monkeypatch.setattr(privilege, "mkdir", interrupt)
    with pytest.raises(InterruptedError):
        box.install("native")
    assert box.p("/opt/hfim").is_dir()
    assert not os.path.lexists(box.p("/srv/hfim"))
    monkeypatch.setattr(privilege, "mkdir", mkdir)
    assert box.install("native") == 0, box.text
    assert box.p("/srv/hfim").is_dir()


@pytest.mark.parametrize("conflict", ["two_trees", "old_tree", "root_link", "parent_link",
                                      "existing_data", "plan_link"])
def test_conflict_is_reported_before_an_earlier_root_changes(box, tmp_path, conflict):
    directory = box.p("/var/lib")
    directory.mkdir(parents=True)
    if conflict == "two_trees":
        (directory / "fim").mkdir()
        (directory / "hfim").mkdir()
    elif conflict == "old_tree":
        (directory / "fim").mkdir()
    elif conflict == "root_link":
        (directory / "hfim").symlink_to(tmp_path)
    elif conflict == "parent_link":
        directory.rmdir()
        directory.symlink_to(tmp_path)
    elif conflict == "existing_data":
        (directory / "hfim").mkdir()
        (directory / "hfim" / "saved.csv").write_text("evidence")
    else:
        box.p("/etc/hfim").mkdir(parents=True)
        box.p("/etc/hfim/server.yaml").symlink_to(tmp_path / "elsewhere")
    assert box.install("native") == EXIT_REFUSED
    assert "layout" in box.text
    assert not os.path.lexists(box.p("/opt/hfim"))
    assert not box.host.privilege.calls


def test_racing_first_lock_creation_keeps_the_locked_inode(box, monkeypatch):
    privilege = box.host.privilege
    create = privilege.ensure_lock_file
    lock = box.p(MACHINE_LOCK)
    held = []

    def competing_acquisition(path):
        with_file = lock.open("xb")
        held.append(with_file)
        fcntl.flock(with_file, fcntl.LOCK_EX)
        create(path)
        assert os.fstat(with_file.fileno()).st_ino == lock.stat().st_ino

    monkeypatch.setattr(privilege, "ensure_lock_file", competing_acquisition)
    try:
        assert box.install("native") == EXIT_REFUSED
        assert "another hfim server command" in box.text
        assert not box.p("/etc/hfim").exists()
    finally:
        for file in held:
            file.close()
