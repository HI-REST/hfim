# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A results store is shared: other people can write the archives a Member
fetches, and the store URI and campaign id can come from a shared template.
Everything here goes through `hfim results` (fim.cli.main), the commands a
Member runs.

- fetch writes only inside <dest>/<campaign_id>: no sibling-prefix name, no
  link that points out, no write through a link extracted earlier, no
  hardlink to a file outside, no device node;
- a campaign id is one path component, checked before it becomes a path or a
  remote command, so push never removes or writes outside its temp dir;
- an ssh:// store quotes every remote value and never reads the host as an
  ssh option.
"""

from __future__ import annotations

import errno
import io
import os
import stat
import sys
import tarfile
from pathlib import Path

import pytest

from fim.cli import main

CID = "camp1"


def _file(tar, name, data=b"marker\n"):
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def _link(tar, name, target, kind=tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    tar.addfile(info)


@pytest.fixture
def area(tmp_path):
    t = tmp_path.resolve()
    (t / "store").mkdir()
    (t / "victim").mkdir()
    (t / "victim" / "keep.txt").write_text("precious\n")
    return t


def _fetch(area, build, dest="out"):
    with tarfile.open(area / "store" / f"{CID}.tar.gz", "w:gz") as tar:
        _file(tar, f"{CID}/injections.csv", b"ok\n")
        build(tar)
    return main(["results", "--store", f"file://{area / 'store'}", "fetch", CID,
                 str(area / dest)])


def _outside(area):
    """Every file under area that is not in the store, the victim's own file
    or the fetch destination's campaign directory."""
    found = []
    for root, _dirs, files in os.walk(area):
        for f in files:
            p = Path(root) / f
            rel = p.relative_to(area).as_posix()
            if rel.startswith("store/") or rel == "victim/keep.txt" \
                    or rel.startswith(f"out/{CID}/"):
                continue
            found.append(rel)
    return found


def test_sibling_prefix_member_is_refused(area, capsys):
    rc = _fetch(area, lambda tar: _file(tar, "../out-evil/A_marker.txt"))
    assert rc == 1
    assert "escapes the destination" in capsys.readouterr().err
    assert not (area / "out-evil").exists()


def test_write_through_an_extracted_link_is_refused(area, capsys):
    def build(tar):
        _link(tar, f"{CID}/link", str(area / "victim"))
        _file(tar, f"{CID}/link/B_marker.txt")
    assert _fetch(area, build) == 1
    assert "escapes the destination" in capsys.readouterr().err
    assert sorted(os.listdir(area / "victim")) == ["keep.txt"]


def test_relative_link_chain_out_of_the_campaign_is_refused(area, capsys):
    """A link that is inside by its text, but outside once an earlier link
    is followed on disk."""
    def build(tar):
        _link(tar, f"{CID}/a", ".")
        _link(tar, f"{CID}/a/b", "../../victim")
        _file(tar, f"{CID}/a/b/C_marker.txt")
    assert _fetch(area, build) == 1
    assert sorted(os.listdir(area / "victim")) == ["keep.txt"]


def test_hardlink_to_an_outside_file_is_refused(area, capsys):
    def build(tar):
        _link(tar, f"{CID}/hard", "../victim/keep.txt", kind=tarfile.LNKTYPE)
    assert _fetch(area, build) == 1
    assert "escapes the destination" in capsys.readouterr().err
    assert os.stat(area / "victim" / "keep.txt").st_nlink == 1


def test_member_outside_the_campaign_directory_is_refused(area, capsys):
    """fetch into a repository must not reach the repository's own files,
    for example .git/hooks."""
    assert _fetch(area, lambda tar: _file(tar, ".git/hooks/post-checkout")) == 1
    assert not (area / "out" / ".git").exists()


def test_device_node_is_refused(area, capsys):
    def build(tar):
        info = tarfile.TarInfo(f"{CID}/fifo")
        info.type = tarfile.FIFOTYPE
        tar.addfile(info)
    assert _fetch(area, build) == 1
    assert "not a file or directory" in capsys.readouterr().err


def test_links_inside_the_campaign_and_mode_bits(area, tmp_path):
    def build(tar):
        info = tarfile.TarInfo(f"{CID}/setuid.bin")
        data = b"x"
        info.size, info.mode = 1, 0o6777
        tar.addfile(info, io.BytesIO(data))
        _link(tar, f"{CID}/golden", "injections.csv")
        _link(tar, f"{CID}/same", f"{CID}/injections.csv", kind=tarfile.LNKTYPE)
    assert _fetch(area, build) == 0
    out = area / "out" / CID
    assert (out / "golden").read_text() == "ok\n"
    assert (out / "same").read_text() == "ok\n"
    mode = stat.S_IMODE(os.stat(out / "setuid.bin").st_mode)
    assert mode & (stat.S_ISUID | stat.S_ISGID | stat.S_IWGRP | stat.S_IWOTH) == 0
    assert _outside(area) == []


# -- a refused fetch changes nothing; one rule for modes on every Python ------

def _store_cli(area):
    return ["results", "--store", f"file://{area / 'store'}"]


def test_a_refused_fetch_leaves_an_existing_run_as_it_was(area, capsys):
    """The archive is checked whole before anything reaches the run: a valid
    member ahead of a refused one does not overwrite the run's own file."""
    run = area / "out" / CID
    run.mkdir(parents=True)
    (run / "injections.csv").write_text("local\n")
    (run / "notes.txt").write_text("mine\n")

    def build(tar):
        _file(tar, f"{CID}/metadata.json", b"archived\n")
        _file(tar, "../rejected.txt")
    assert _fetch(area, build) == 1
    assert "escapes the destination" in capsys.readouterr().err
    assert (run / "injections.csv").read_text() == "local\n"
    assert sorted(os.listdir(run)) == ["injections.csv", "notes.txt"]
    assert sorted(os.listdir(area / "out")) == [CID]  # no staging left behind
    assert not (area / "rejected.txt").exists()


def test_a_fetch_into_an_existing_run_updates_it_and_keeps_the_rest(area):
    """As before: the archive's files replace the run's, files only the run
    has stay."""
    run = area / "out" / CID
    (run / "injection_0001").mkdir(parents=True)
    (run / "injections.csv").write_text("local\n")
    (run / "notes.txt").write_text("mine\n")

    def build(tar):
        _file(tar, f"{CID}/injection_0001/state.json", b"{}")
        _file(tar, f"{CID}/injection_0002/state.json", b"{}")
    assert _fetch(area, build) == 0
    assert (run / "injections.csv").read_text() == "ok\n"
    assert (run / "notes.txt").read_text() == "mine\n"
    assert (run / "injection_0001" / "state.json").read_text() == "{}"
    assert (run / "injection_0002" / "state.json").read_text() == "{}"
    assert sorted(os.listdir(area / "out")) == [CID]


def test_a_run_directory_that_cannot_be_written_is_refused_before_any_move(area, capsys):
    run = area / "out" / CID
    (run / "ro").mkdir(parents=True)
    (run / "injections.csv").write_text("local\n")
    (run / "ro").chmod(0o555)
    try:
        assert _fetch(area, lambda tar: _file(tar, f"{CID}/ro/new.txt")) == 1
        assert "cannot write" in capsys.readouterr().err
        assert (run / "injections.csv").read_text() == "local\n"
        assert os.listdir(run / "ro") == []
    finally:
        (run / "ro").chmod(0o755)


def test_a_run_that_is_a_link_is_not_written_through(area, capsys):
    (area / "out").mkdir()
    os.symlink(area / "victim", area / "out" / CID)
    assert _fetch(area, lambda tar: None) == 1
    assert sorted(os.listdir(area / "victim")) == ["keep.txt"]


def test_a_read_only_directory_round_trips(tmp_path):
    """Directory modes are not restored (tarfile's data filter rule), so a
    read-only directory never blocks its own files; the same on a Python
    without tarfile.data_filter, where the directory used to be made
    read-only before its files were written."""
    src = tmp_path / "run"
    sub = src / "injection_0001"
    sub.mkdir(parents=True)
    (sub / "state.json").write_text("{}")
    sub.chmod(0o555)
    out = tmp_path / "out"
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    try:
        assert main(cli + ["push", CID, str(src)]) == 0
        assert main(cli + ["fetch", CID, str(out)]) == 0
        restored = out / CID / "injection_0001"
        assert (restored / "state.json").read_text() == "{}"
        assert os.access(restored, os.W_OK)
    finally:
        sub.chmod(0o755)


def test_hardlinks_get_the_same_modes_as_files(tmp_path):
    """One mode rule for a regular file and every name of a hardlinked one,
    on every supported Python: group/other write dropped, owner read and
    write kept, execute only when the owner had it."""
    src = tmp_path / "run"
    src.mkdir()
    for name in ("metadata.json", "injections.csv"):
        (src / name).write_text("x\n")
        (src / name).chmod(0o664)
    os.link(src / "injections.csv", src / "same.csv")
    (src / "tool.sh").write_text("#!/bin/sh\n")
    (src / "tool.sh").chmod(0o777)
    (src / "readonly.txt").write_text("r\n")
    (src / "readonly.txt").chmod(0o444)
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    assert main(cli + ["fetch", CID, str(tmp_path / "out")]) == 0
    got = tmp_path / "out" / CID
    assert (got / "injections.csv").samefile(got / "same.csv")
    modes = {n: oct(stat.S_IMODE(os.stat(got / n).st_mode))
             for n in ("metadata.json", "injections.csv", "same.csv",
                       "tool.sh", "readonly.txt")}
    assert modes == {"metadata.json": "0o644", "injections.csv": "0o644",
                     "same.csv": "0o644", "tool.sh": "0o755",
                     "readonly.txt": "0o644"}


@pytest.mark.parametrize("cid", ["../escape", "/abs/x", "a/b", "..", ".", "x;y", ""])
def test_campaign_id_must_be_one_name(cid, tmp_path, capsys):
    """push, fetch and url refuse an id that is not one path component,
    before it reaches a path or a command."""
    camp = tmp_path / "camp"
    camp.mkdir()
    (camp / "injections.csv").write_text("x\n")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("precious\n")
    uri = f"file://{tmp_path / 'store'}"
    for argv in (["push", cid, str(camp)], ["fetch", cid, str(tmp_path / "out")],
                 ["url", cid]):
        assert main(["results", "--store", uri, *argv]) == 1
        assert "not a campaign id" in capsys.readouterr().err
    assert (victim / "keep.txt").read_text() == "precious\n"


def test_push_with_an_absolute_id_removes_nothing(tmp_path, capsys):
    """The old put() ran rmtree(Path(tmp).parent) on <tmp>/<id>: an absolute
    id made that the parent of the id."""
    camp = tmp_path / "camp"
    camp.mkdir()
    (camp / "injections.csv").write_text("x\n")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("precious\n")
    uri = f"file://{tmp_path / 'store'}"
    assert main(["results", "--store", uri, "push", str(victim / "x"), str(camp)]) == 1
    assert (victim / "keep.txt").read_text() == "precious\n"


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """A stand-in ssh first on PATH. It records its argv and runs the last
    argument with sh -c, as sshd does with the remote command; nothing
    leaves the machine. Its 'store host' is the local file system."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "ssh-argv.log"
    script = bindir / "ssh"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$*\" >> '{log}'\n"
        "for a; do last=\"$a\"; done\n"
        "exec sh -c \"$last\"\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return log


def test_ssh_store_quotes_the_store_path(tmp_path, fake_ssh, capsys):
    marker = tmp_path / "MARKER_from_uri"
    root = tmp_path / "srv"
    uri = f"ssh://store.invalid{root}/results$(touch${{IFS}}{marker})"
    main(["results", "--store", uri, "url", CID])
    assert not marker.exists()


def test_ssh_store_round_trip_with_shell_characters_in_the_path(tmp_path, fake_ssh, capsys):
    camp = tmp_path / "camp"
    camp.mkdir()
    (camp / "injections.csv").write_text("ok\n")
    root = tmp_path / "srv" / "a b;$x"
    uri = f"ssh://store.invalid{root}"
    assert main(["results", "--store", uri, "push", CID, str(camp)]) == 0
    assert (root / f"{CID}.tar.gz").is_file()
    assert main(["results", "--store", uri, "url", CID]) == 0
    assert main(["results", "--store", uri, "fetch", CID, str(tmp_path / "back")]) == 0
    assert (tmp_path / "back" / CID / "injections.csv").read_text() == "ok\n"


def test_ssh_store_host_is_never_an_option(tmp_path, fake_ssh, capsys):
    assert main(["results", "--store", "ssh://-oProxyCommand=id/srv/results",
                 "url", CID]) == 1
    assert "must not start with '-'" in capsys.readouterr().err
    assert not fake_ssh.exists() or "-oproxycommand" not in fake_ssh.read_text().lower()


def test_ssh_store_puts_the_destination_after_double_dash(tmp_path, fake_ssh, capsys):
    main(["results", "--store", f"ssh://user@store.invalid{tmp_path}/srv", "url", CID])
    first = fake_ssh.read_text().splitlines()[0].split(" ")
    assert first[:2] == ["--", "user@store.invalid"]


# -- round 3: a fetch writes the run in place, after checking the whole -----
# -- archive against the run as it will be ----------------------------------

@pytest.fixture
def pushed_run(tmp_path):
    """An archive of injections.csv and states/summary.json, pushed, and an
    existing run with local copies of both: what `hfim results fetch` sees
    when a Member restores a run they already have."""
    src = tmp_path / "source"
    (src / "states").mkdir(parents=True)
    dest = tmp_path / "runs"
    run = dest / CID
    (run / "states").mkdir(parents=True)
    names = ("injections.csv", "states/summary.json")
    for name in names:
        (src / name).write_text("archive")
        (run / name).write_text("local")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    return cli + ["fetch", CID, str(dest)], run, names


def test_a_run_with_a_directory_on_another_mount_is_restored_whole(pushed_run, monkeypatch):
    """states/ on another file system (a mount in the run): no rename may
    cross it. Where the test runs on one file system, a rename into states/
    from anywhere else fails with EXDEV, as it does across a real mount."""
    import errno
    args, run, names = pushed_run
    states = os.stat(run / "states")
    real_replace, real_rename = os.replace, os.rename
    into_states = []

    def in_states(path, dir_fd):
        """Whether path names an entry of states/: resolved against dir_fd
        when the rename gives one, as the kernel does."""
        if dir_fd is not None:
            return os.path.samestat(os.fstat(dir_fd), states)
        return os.path.samestat(os.stat(os.path.dirname(os.path.realpath(path))), states)

    def guarded(real):
        def move(src, dst, *a, src_dir_fd=None, dst_dir_fd=None, **kw):
            inside = [in_states(src, src_dir_fd), in_states(dst, dst_dir_fd)]
            if inside[0] != inside[1]:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            into_states.append(inside[1])
            return real(src, dst, *a, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, **kw)
        return move
    monkeypatch.setattr(os, "replace", guarded(real_replace))
    monkeypatch.setattr(os, "rename", guarded(real_rename))
    assert main(args) == 0
    assert [(run / n).read_text() for n in names] == ["archive", "archive"]
    assert True in into_states  # the guard saw the move into states/


def test_a_read_only_file_of_the_run_is_refused_and_kept(pushed_run, capsys):
    if os.geteuid() == 0:
        pytest.skip("root may write a read-only file")
    args, run, names = pushed_run
    csv = run / "injections.csv"
    csv.chmod(0o444)
    try:
        assert main(args) == 1
        assert "read-only file" in capsys.readouterr().err
        assert csv.read_text() == "local"
        assert stat.S_IMODE(csv.stat().st_mode) == 0o444
        assert (run / "states" / "summary.json").read_text() == "local"
    finally:
        csv.chmod(0o644)


def test_a_writable_run_in_a_read_only_results_directory_is_fetched(pushed_run):
    if os.geteuid() == 0:
        pytest.skip("root writes any directory")
    args, run, names = pushed_run
    run.parent.chmod(0o555)
    try:
        assert main(args) == 0
        assert [(run / n).read_text() for n in names] == ["archive", "archive"]
        assert sorted(os.listdir(run.parent)) == [CID]
    finally:
        run.parent.chmod(0o755)


def test_a_link_is_checked_against_the_links_the_run_keeps(tmp_path, capsys):
    """summary.csv -> data/summary.csv is inside the archive by its text;
    the run keeps its own data link to a sibling run, so once fetched the
    alias would name the sibling's file."""
    src = tmp_path / "source"
    src.mkdir()
    (src / "summary.csv").symlink_to("data/summary.csv")
    dest = tmp_path / "runs"
    run = dest / CID
    run.mkdir(parents=True)
    (dest / "two").mkdir()
    (dest / "two" / "summary.csv").write_text("run two")
    (run / "data").symlink_to("../two", target_is_directory=True)
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    assert main(cli + ["fetch", CID, str(dest)]) == 1
    assert "link escapes the destination" in capsys.readouterr().err
    assert not (run / "summary.csv").exists() and not (run / "summary.csv").is_symlink()


def test_a_link_is_checked_after_the_later_links_of_the_archive(area, capsys):
    """x -> y/.. is inside while y is absent; y -> . arrives later and puts
    x at the fetch destination. Each link is checked against the tree as it
    will be, not as it is when the link is read."""
    def build(tar):
        _link(tar, f"{CID}/x", "y/..")
        _link(tar, f"{CID}/y", ".")
    assert _fetch(area, build) == 1
    assert "link escapes the destination" in capsys.readouterr().err
    assert not (area / "out" / CID / "x").is_symlink()


def test_a_hardlink_to_a_file_the_archive_lacks_is_refused(area, capsys):
    def build(tar):
        _link(tar, f"{CID}/hard", f"{CID}/missing.csv", kind=tarfile.LNKTYPE)
    assert _fetch(area, build) == 1
    assert "names no earlier file" in capsys.readouterr().err
    assert not (area / "out" / CID).exists()


def test_a_link_of_the_run_is_replaced_not_written_through(area):
    """A file of the archive where the run has a link replaces the link; the
    file the link named is not touched."""
    run = area / "out" / CID
    run.mkdir(parents=True)
    os.symlink(area / "victim" / "keep.txt", run / "injections.csv")
    assert _fetch(area, lambda tar: None) == 0
    assert not (run / "injections.csv").is_symlink()
    assert (run / "injections.csv").read_text() == "ok\n"
    assert (area / "victim" / "keep.txt").read_text() == "precious\n"


# -- round 4: names a file system takes as one entry, the directories the --
# -- write really opens, and hardlinks that cannot be made -----------------

def _case_insensitive(path) -> bool:
    probe = Path(path) / "hfim-Case-Probe"
    probe.mkdir()
    try:
        return (Path(path) / "HFIM-CASE-PROBE").exists()
    finally:
        probe.rmdir()


@pytest.mark.parametrize("one, two", [
    ("Data", "data"),
    ("café", "café"),   # composed and decomposed e acute
], ids=["case", "unicode-form"])
def test_two_names_one_file_system_takes_as_one_are_refused(area, capsys, one, two):
    def build(tar):
        _file(tar, f"{CID}/{one}/a.txt")
        _file(tar, f"{CID}/{two}/b.txt")
    assert _fetch(area, build) == 1
    assert "letter case or Unicode form" in capsys.readouterr().err
    assert not (area / "out" / CID).exists()


def test_an_archive_name_the_run_spells_otherwise_is_refused(pushed_run, capsys):
    """The run has States/, the archive states/: one directory where letter
    case is ignored, two names to the plan."""
    args, run, names = pushed_run
    (run / "states" / "summary.json").unlink()
    (run / "states").rmdir()
    (run / "States").mkdir()
    (run / "States" / "keep.json").write_text("local")
    assert main(args) == 1
    assert "letter case or Unicode form" in capsys.readouterr().err
    assert (run / "injections.csv").read_text() == "local"
    assert sorted(os.listdir(run)) == ["States", "injections.csv"]


def test_a_link_through_another_spelling_of_an_archive_link_is_refused(area, capsys):
    """L -> y/z/../.. stays in the run if y is nothing, and leaves it where y
    is the link Y -> '.'. The plan does not guess which: it refuses."""
    def build(tar):
        info = tarfile.TarInfo(f"{CID}/z")
        info.type = tarfile.DIRTYPE
        info.mode = 0o755
        tar.addfile(info)
        _link(tar, f"{CID}/Y", ".")
        _link(tar, f"{CID}/L", "y/z/../..")
    assert _fetch(area, build) == 1
    assert "letter case or Unicode form" in capsys.readouterr().err
    assert not (area / "out" / CID).exists()


def test_a_case_alias_archive_writes_nothing_outside_the_run(tmp_path, capsys):
    """The round 3 judge's archive: on a case-insensitive file system l is the
    link L to the fetch destination, so l/run2/injections.csv is another
    run's file and m/OUTSIDE_DEST.txt lands above the destination."""
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive tmp file system (macOS default)")
    store = tmp_path / "store"
    store.mkdir()
    dest = tmp_path / "dest"
    (dest / "run2").mkdir(parents=True)
    victim = dest / "run2" / "injections.csv"
    victim.write_text("other member run, untouched\n")
    with tarfile.open(store / "run1.tar.gz", "w:gz") as tar:
        for d in ("run1", "run1/z"):
            info = tarfile.TarInfo(d)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        _link(tar, "run1/Y", ".")
        _link(tar, "run1/L", "y/z/../..")
        _link(tar, "run1/M", "y/y/z/../../..")
        _file(tar, "run1/l/run2/injections.csv", b"WRITTEN BY ARCHIVE\n")
        _file(tar, "run1/m/OUTSIDE_DEST.txt", b"WRITTEN BY ARCHIVE\n")
    rc = main(["results", "--store", f"file://{store}", "fetch", "run1", str(dest)])
    assert rc == 1
    assert "letter case or Unicode form" in capsys.readouterr().err
    assert victim.read_text() == "other member run, untouched\n"
    assert not (tmp_path / "OUTSIDE_DEST.txt").exists()
    assert not (dest / "run1").exists()


def _after_check(monkeypatch, change):
    """Run change() between the check of a fetch and its write."""
    from fim.core import results_store
    checked = results_store._FetchPlan.check

    def check(plan):
        checked(plan)
        change()
    monkeypatch.setattr(results_store._FetchPlan, "check", check)


def test_a_directory_swapped_for_a_link_after_the_check_is_not_written_through(
        pushed_run, monkeypatch, tmp_path, capsys):
    """Whatever names the file system takes as equal, the write reaches each
    directory without following a link: a link put in place of states/
    after the check is refused, and the directory it names is untouched."""
    args, run, names = pushed_run
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "summary.json").write_text("outside")

    def swap():
        os.rename(run / "states", tmp_path / "states-moved")
        os.symlink(outside, run / "states")
    _after_check(monkeypatch, swap)
    assert main(args) == 1
    assert "not a directory of the run" in capsys.readouterr().err
    assert (outside / "summary.json").read_text() == "outside"
    assert sorted(os.listdir(outside)) == ["summary.json"]


def test_a_directory_replaced_after_the_check_is_refused(pushed_run, monkeypatch,
                                                         tmp_path, capsys):
    args, run, names = pushed_run

    def swap():
        os.rename(run / "states", tmp_path / "states-moved")
        (run / "states").mkdir()
    _after_check(monkeypatch, swap)
    assert main(args) == 1
    assert "another directory" in capsys.readouterr().err
    assert os.listdir(run / "states") == []


@pytest.fixture
def pushed_hardlinked_run(tmp_path):
    """metadata.json and states/metadata.json are one file in the pushed
    run; the run being restored has its own two files."""
    src = tmp_path / "source"
    (src / "states").mkdir(parents=True)
    names = ("metadata.json", "states/metadata.json")
    (src / names[0]).write_text("archive")
    os.link(src / names[0], src / names[1])
    dest = tmp_path / "runs"
    run = dest / CID
    (run / "states").mkdir(parents=True)
    for name in names:
        (run / name).write_text("local")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    with tarfile.open(tmp_path / "store" / f"{CID}{'.tar.gz'}") as tar:
        assert tar.getmember(f"{CID}/{names[1]}").islnk()
    return cli + ["fetch", CID, str(dest)], run, names


@pytest.mark.parametrize("code", ["EXDEV", "EPERM", "EMLINK"])
def test_a_hardlink_the_file_system_refuses_is_restored_as_a_copy(
        pushed_hardlinked_run, monkeypatch, code):
    """states/ on another file system (EXDEV), or one without hardlinks: the
    second name becomes a copy of the file, and no file of the run is lost."""
    import errno
    args, run, names = pushed_hardlinked_run

    def link(*a, **kw):
        raise OSError(getattr(errno, code), os.strerror(getattr(errno, code)))
    monkeypatch.setattr(os, "link", link)
    assert main(args) == 0
    assert [(run / n).read_text() for n in names] == ["archive", "archive"]
    assert [stat.S_IMODE((run / n).stat().st_mode) for n in names] == [0o644, 0o644]
    assert not [p for p in os.listdir(run / "states") if "hfim-fetch" in p]


def test_a_replacement_that_fails_keeps_the_file_of_the_run(pushed_run, monkeypatch,
                                                            capsys):
    """The new file is written beside the old one and renamed over it: a
    write that fails (a full disk) leaves the run's file as it was."""
    import errno
    import shutil
    args, run, names = pushed_run
    copy = shutil.copyfileobj
    calls = []

    def copyfileobj(src, dst, *a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return copy(src, dst, *a, **kw)
    monkeypatch.setattr(shutil, "copyfileobj", copyfileobj)
    assert main(args) == 1
    assert "No space left" in capsys.readouterr().err
    assert (run / "injections.csv").read_text() == "archive"
    assert (run / "states" / "summary.json").read_text() == "local"
    assert sorted(os.listdir(run / "states")) == ["summary.json"]


@pytest.mark.parametrize("order", [
    ("injections.csv", "states/summary.json", "states"),
    ("injections.csv", "states", "states/summary.json"),
], ids=["file-after-child", "file-before-child"])
def test_a_file_where_the_archive_needs_a_directory_is_refused(tmp_path, capsys, order):
    store = tmp_path / "store"
    store.mkdir()
    run = tmp_path / "runs" / CID
    run.mkdir(parents=True)
    (run / "injections.csv").write_bytes(b"local")
    with tarfile.open(store / f"{CID}.tar.gz", "w:gz") as tar:
        for name in order:
            _file(tar, f"{CID}/{name}", b"archive")
    rc = main(["results", "--store", f"file://{store}", "fetch", CID, str(run.parent)])
    assert rc == 1
    assert (run / "injections.csv").read_bytes() == b"local"
    assert not (run / "states").exists()


# -- round 5: a fetch reads nothing above the run, and its temporary names --
# -- fit any name the file system takes --------------------------------------

def test_a_run_in_a_search_only_results_directory_is_fetched(pushed_run):
    """The member may reach their run but not list the other runs (0111)."""
    if os.geteuid() == 0:
        pytest.skip("root lists any directory")
    args, run, names = pushed_run
    run.parent.chmod(0o111)
    try:
        assert not os.access(run.parent, os.R_OK)
        assert main(args) == 0
    finally:
        run.parent.chmod(0o755)
    assert [(run / n).read_text() for n in names] == ["archive", "archive"]


def test_a_run_in_a_write_and_search_only_results_directory_is_fetched(pushed_run):
    if os.geteuid() == 0:
        pytest.skip("root lists any directory")
    args, run, names = pushed_run
    run.parent.chmod(0o333)
    try:
        assert main(args) == 0
    finally:
        run.parent.chmod(0o755)
    assert [(run / n).read_text() for n in names] == ["archive", "archive"]


def test_a_long_name_the_file_system_takes_is_fetched(tmp_path):
    """60 four-byte characters and .csv: 244 bytes, under a NAME_MAX of 255.
    The temporary name must fit too, whatever the member is called."""
    name = "\U0001d6fc" * 60 + ".csv"
    src = tmp_path / "source"
    src.mkdir()
    run = tmp_path / "runs" / CID
    run.mkdir(parents=True)
    names = ("injections.csv", name)
    for n in names:
        (src / n).write_text("archive")
        (run / n).write_text("local")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    assert main(cli + ["fetch", CID, str(run.parent)]) == 0
    assert [(run / n).read_text() for n in names] == ["archive", "archive"]
    assert sorted(os.listdir(run)) == sorted(names)


def test_temporary_names_have_one_length_and_hold_no_member_name(pushed_run, monkeypatch):
    from fim.core import results_store
    args, run, names = pushed_run
    made = []
    copy = results_store._copy

    def spy(tar, member, fd, tmp):
        made.append(tmp)
        return copy(tar, member, fd, tmp)
    monkeypatch.setattr(results_store, "_copy", spy)
    assert main(args) == 0
    assert len(made) == len(names)
    assert len({len(os.fsencode(t)) for t in made}) == 1
    assert not [t for t in made for n in names if os.path.basename(n) in t]


def test_a_member_name_longer_than_the_file_system_takes_is_refused_first(
        pushed_run, tmp_path, capsys):
    """injections.csv comes first in the archive; the over-long name after it
    must not leave the run with the archive's injections.csv and nothing
    else: it is refused before anything is written."""
    args, run, names = pushed_run
    longest = os.pathconf(run, "PC_NAME_MAX")
    store = tmp_path / "store" / f"{CID}.tar.gz"
    with tarfile.open(store, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        _file(tar, f"{CID}/injections.csv", b"archive")
        _file(tar, f"{CID}/" + "a" * (longest + 1), b"archive")
    assert main(args) == 1
    assert "longer than" in capsys.readouterr().err
    assert (run / "injections.csv").read_text() == "local"
    assert not [p for p in os.listdir(run) if "hfim-fetch" in p]


def test_a_name_the_file_system_takes_is_fetched_whatever_its_byte_count(
        pushed_run, capsys):
    """APFS and HFS+ limit a name to 255 characters, not bytes: 100 CJK
    characters and .csv (304 bytes) are a valid name there and must be
    fetched, as main does. Where the file system refuses the name, the
    test has nothing to check."""
    args, run, names = pushed_run
    name = "\u65e5" * 100 + ".csv"
    try:
        (run / name).write_text("local")
    except OSError as exc:
        if exc.errno == errno.ENAMETOOLONG:
            pytest.skip("this file system does not take the name")
        raise
    src = run.parent.parent / "source"
    (src / name).write_text("archive")
    cli = args[:3]
    assert main(cli + ["push", CID, str(src)]) == 0
    assert main(args) == 0, capsys.readouterr().err
    assert (run / name).read_text() == "archive"
    assert (run / "injections.csv").read_text() == "archive"


def test_a_name_is_judged_by_the_directory_that_will_hold_it(
        pushed_run, monkeypatch, capsys):
    """states/ is another mount whose file system refuses a name the run's
    own file system takes. The name goes under states/injection_0001,
    which does not exist yet: the check asks states/, the deepest directory
    there is, and refuses before injections.csv is replaced."""
    args, run, names = pushed_run
    src = run.parent.parent / "source"
    name = "n" * 120 + ".csv"
    (src / "states" / "injection_0001").mkdir()
    (src / "states" / "injection_0001" / name).write_text("archive")
    assert main(args[:3] + ["push", CID, str(src)]) == 0
    states = os.stat(run / "states")
    real_lstat = os.lstat

    def lstat(path, *, dir_fd=None):
        if dir_fd is not None and path == name:
            here = os.fstat(dir_fd)
            if (here.st_dev, here.st_ino) == (states.st_dev, states.st_ino):
                raise OSError(errno.ENAMETOOLONG, "File name too long", path)
        return real_lstat(path, dir_fd=dir_fd)
    monkeypatch.setattr(os, "lstat", lstat)
    assert main(args) == 1
    assert "longer than" in capsys.readouterr().err
    assert (run / "injections.csv").read_text() == "local"
    assert not (run / "states" / "injection_0001").exists()


def test_a_long_destination_path_does_not_make_a_name_too_long(tmp_path, capsys):
    """The destination path is close to PATH_MAX; the member name itself
    is short. The check looks the name up relative to its directory, so the
    fetch restores it, as main and round 5 did."""
    src = tmp_path / "source"
    src.mkdir()
    name = "m" * 120 + ".csv"
    (src / name).write_text("archive")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    dest = tmp_path
    fd = os.open(dest, os.O_RDONLY)
    try:
        depth = 0
        while len(os.fsencode(str(dest))) < limit - 100:
            os.mkdir("d" * 50, dir_fd=fd)
            nfd = os.open("d" * 50, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nfd
            dest = dest / ("d" * 50)
            depth += 1
    finally:
        os.close(fd)
    assert main(cli + ["fetch", CID, str(dest)]) == 0, capsys.readouterr().err
    got = os.open(dest / CID, os.O_RDONLY) if len(os.fsencode(str(dest / CID / name))) < limit else None
    if got is None:
        dfd = os.open(str(dest), os.O_RDONLY)
        try:
            run_fd = os.open(CID, os.O_RDONLY, dir_fd=dfd)
            ffd = os.open(name, os.O_RDONLY, dir_fd=run_fd)
            assert os.read(ffd, 100) == b"archive"
            for f in (ffd, run_fd):
                os.close(f)
        finally:
            os.close(dfd)
    else:
        os.close(got)
        assert (dest / CID / name).read_text() == "archive"


def test_a_run_is_fetched_again_into_a_deep_working_directory(
        tmp_path, monkeypatch, capsys):
    """The working directory is close to PATH_MAX and the fetch uses the
    default destination (.). The second fetch replaces the first one's
    file, as main does: no system call may need the long absolute path."""
    src = tmp_path / "source"
    src.mkdir()
    name = "m" * 120 + ".csv"
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    deep = tmp_path
    monkeypatch.chdir(tmp_path)
    while len(os.fsencode(str(deep))) < limit - 100:
        os.mkdir("d" * 50)
        os.chdir("d" * 50)
        deep = deep / ("d" * 50)
    for text in ("first", "second"):
        (src / name).write_text(text)
        assert main(cli + ["push", CID, str(src)]) == 0
        assert main(cli + ["fetch", CID]) == 0, capsys.readouterr().err
        with open(os.path.join(CID, name)) as got:
            assert got.read() == text


def test_a_run_spelled_otherwise_next_to_the_destination_run(tmp_path, capsys):
    """The destination holds Run1, the fetch asks for run1. Where letter case
    is ignored that is the same directory under another campaign's spelling:
    refused, Run1 kept, also when the destination cannot be listed. Where
    case counts they are two campaigns: run1 is fetched beside Run1."""
    src = tmp_path / "source"
    src.mkdir()
    (src / "injections.csv").write_text("archive")
    dest = tmp_path / "runs"
    other = dest / "Run1"
    other.mkdir(parents=True)
    (other / "injections.csv").write_text("other campaign")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", "run1", str(src)]) == 0
    fetch = cli + ["fetch", "run1", str(dest)]
    if _case_insensitive(tmp_path):
        assert main(fetch) == 1
        assert "letter case" in capsys.readouterr().err
        if os.geteuid() != 0:
            dest.chmod(0o111)
            try:
                assert main(fetch) == 1
                assert "letter case" in capsys.readouterr().err
            finally:
                dest.chmod(0o755)
        assert os.listdir(dest) == ["Run1"]
        assert os.listdir(other) == ["injections.csv"]
    else:
        assert main(fetch) == 0
        assert sorted(os.listdir(dest)) == ["Run1", "run1"]
        assert (dest / "run1" / "injections.csv").read_text() == "archive"
    assert (other / "injections.csv").read_text() == "other campaign"


def test_a_run_whose_spelling_cannot_be_read_is_refused(pushed_run, monkeypatch, capsys):
    """Where letter case is ignored, the kernel gives no stored name (no
    F_GETPATH, as on Linux) and the destination cannot be listed, the fetch
    cannot tell the run from another campaign's: it refuses, unchanged."""
    import fcntl
    args, run, names = pushed_run
    if not _case_insensitive(run.parent) or os.geteuid() == 0:
        pytest.skip("needs a case-insensitive file system and a non-root user")
    monkeypatch.delattr(fcntl, "F_GETPATH", raising=False)
    run.parent.chmod(0o111)
    try:
        assert main(args) == 1
    finally:
        run.parent.chmod(0o755)
    assert "cannot tell" in capsys.readouterr().err
    assert [(run / n).read_text() for n in names] == ["local", "local"]


# -- round 9: every system call of a fetch is relative to the destination's --
# -- descriptor, so no path length counts, wherever the destination is -------

LONG = "m" * 120 + ".csv"


def _near_path_max(base: Path) -> Path:
    """A new directory below base whose absolute path is PC_PATH_MAX minus
    100 bytes: a 124-byte name below it makes an absolute path longer than
    PATH_MAX, while every name is far below NAME_MAX."""
    limit = os.pathconf(base, "PC_PATH_MAX")
    desired = limit - 100
    deep = base
    while len(os.fsencode(str(deep))) + 201 < desired - 1:
        deep = deep / ("d" * 200)
    deep = deep / ("e" * (desired - len(os.fsencode(str(deep))) - 1))
    deep.mkdir(parents=True)
    assert len(os.fsencode(str(deep))) == desired
    return deep


def _read_at(top: Path, *names: str) -> str:
    """The text of top/names, opened one name at a time (top/names itself
    may be longer than PATH_MAX)."""
    fd = os.open(str(top), os.O_RDONLY)
    try:
        for name in names[:-1]:
            nfd = os.open(name, os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nfd
        ffd = os.open(names[-1], os.O_RDONLY, dir_fd=fd)
        try:
            return os.read(ffd, 1000).decode()
        finally:
            os.close(ffd)
    finally:
        os.close(fd)


def _push(tmp_path, cid, text, name=LONG):
    src = tmp_path / "source"
    src.mkdir(exist_ok=True)
    (src / name).write_text(text)
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", cid, str(src)]) == 0
    return cli


@pytest.mark.parametrize("mode", [0o755, 0o333], ids=["0755", "0333"])
def test_a_sibling_destination_near_path_max_is_fetched(tmp_path, monkeypatch, capsys, mode):
    """R8-FALLBACK-PATH. job/ and runs/ share a parent PATH_MAX - 100 bytes
    long; the fetch runs in job/ into ../runs, a short relative path to a
    destination outside the working directory. With runs/ write-and-search
    only (0333) the fetch must still restore the 124-byte name, as main
    does: the name is looked up relative to its directory, not by the
    absolute path."""
    if mode == 0o333 and os.geteuid() == 0:
        pytest.skip("root reads any directory")
    cli = _push(tmp_path, "run1", "archive")
    parent = _near_path_max(tmp_path.resolve())
    (parent / "job").mkdir()
    (parent / "runs").mkdir()
    monkeypatch.chdir(parent / "job")
    os.chmod("../runs", mode)
    try:
        assert main(cli + ["fetch", "run1", "../runs"]) == 0, capsys.readouterr().err
    finally:
        os.chmod("../runs", 0o755)
    assert _read_at(parent / "runs", "run1", LONG) == "archive"


def test_a_run_is_fetched_again_into_a_sibling_near_path_max(tmp_path, monkeypatch, capsys):
    """R8-SIBLING-REFETCH. The same layout, fetched twice: the second fetch
    replaces the first one's file, as main does, though the run's files have
    absolute paths longer than PATH_MAX."""
    parent = _near_path_max(tmp_path.resolve())
    (parent / "job").mkdir()
    (parent / "runs").mkdir()
    monkeypatch.chdir(parent / "job")
    for text in ("first", "second"):
        cli = _push(tmp_path, "run1", text)
        assert main(cli + ["fetch", "run1", "../runs"]) == 0, capsys.readouterr().err
        assert _read_at(parent / "runs", "run1", LONG) == text


def test_a_run_is_fetched_again_into_a_deep_absolute_destination(
        tmp_path, monkeypatch, capsys):
    """The destination is given as an absolute path PATH_MAX - 100 bytes
    long and the working directory is not above it: both fetches restore
    the file (main fails both)."""
    dest = _near_path_max(tmp_path.resolve())
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    for text in ("first", "second"):
        cli = _push(tmp_path, "run1", text)
        assert main(cli + ["fetch", "run1", str(dest)]) == 0, capsys.readouterr().err
        assert _read_at(dest, "run1", LONG) == text


def test_a_new_run_in_a_write_and_search_only_results_directory_is_fetched(tmp_path):
    """The run does not exist yet and the results directory is 0333: the
    fetch makes the run and restores it, as main does."""
    if os.geteuid() == 0:
        pytest.skip("root reads any directory")
    cli = _push(tmp_path, CID, "archive", "injections.csv")
    runs = tmp_path / "runs"
    runs.mkdir()
    runs.chmod(0o333)
    try:
        assert main(cli + ["fetch", CID, str(runs)]) == 0
    finally:
        runs.chmod(0o755)
    assert (runs / CID / "injections.csv").read_text() == "archive"


def _with_member(tmp_path, cid, rel):
    """A pushed run holding injections.csv, rebuilt to add the member rel
    (with the directories above it) that no file system may hold."""
    cli = _push(tmp_path, cid, "archive", "injections.csv")
    archive = tmp_path / "store" / f"{cid}.tar.gz"
    with tarfile.open(archive) as tar:
        kept = [(m, tar.extractfile(m).read() if m.isfile() else None)
                for m in tar.getmembers()]
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tar:
        for member, data in kept:
            tar.addfile(member, io.BytesIO(data) if data is not None else None)
        parts = rel.split("/")
        for n in range(1, len(parts)):
            d = tarfile.TarInfo(f"{cid}/" + "/".join(parts[:n]))
            d.type, d.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(d)
        _file(tar, f"{cid}/{rel}", b"archive")
    return cli


@pytest.mark.parametrize("case", ["new run", "run", "states"])
def test_a_name_too_long_below_a_write_and_search_only_directory_is_refused_first(
        tmp_path, capsys, case):
    """Round 7 (perm_probe A, C, D). The directory that will hold the
    over-long name, or the results directory of a new run, is 0333. The
    name is refused before anything is written: no partial new run, the
    existing run's injections.csv kept."""
    if os.geteuid() == 0:
        pytest.skip("root reads any directory")
    runs = tmp_path / "runs"
    runs.mkdir()
    name = "a" * (os.pathconf(runs, "PC_NAME_MAX") + 1)
    rel = name if case != "states" else f"states/injection_0001/{name}"
    cli = _with_member(tmp_path, CID, rel)
    run = runs / CID
    if case == "new run":
        closed = runs
    else:
        (run / "states").mkdir(parents=True)
        (run / "injections.csv").write_text("local")
        closed = run if case == "run" else run / "states"
    closed.chmod(0o333)
    try:
        assert main(cli + ["fetch", CID, str(runs)]) == 1
    finally:
        closed.chmod(0o755)
    assert "longer than" in capsys.readouterr().err
    if case == "new run":
        assert not run.exists()
    else:
        assert (run / "injections.csv").read_text() == "local"
        assert sorted(os.listdir(run)) == ["injections.csv", "states"]
        assert os.listdir(run / "states") == []


def test_an_over_long_name_in_any_script_is_refused_first(tmp_path, capsys):
    """Round 6 (overlong.py cjk): 252 CJK characters and .csv are too long
    for APFS (characters) and for Linux (bytes) alike."""
    runs = tmp_path / "runs"
    run = runs / CID
    run.mkdir(parents=True)
    (run / "injections.csv").write_text("local")
    cli = _with_member(tmp_path, CID, "日" * 252 + ".csv")
    assert main(cli + ["fetch", CID, str(runs)]) == 1
    assert "longer than" in capsys.readouterr().err
    assert os.listdir(run) == ["injections.csv"]
    assert (run / "injections.csv").read_text() == "local"


def _full_run(tmp_path, text):
    """A run with a subdirectory, a link and a hardlink, pushed."""
    src = tmp_path / "source"
    (src / "states" / "injection_0001").mkdir(parents=True, exist_ok=True)
    for f in (src / "injections.csv", src / "states" / "injection_0001" / "state.json"):
        f.write_text(text)
    if not (src / "summary.csv").is_symlink():
        os.symlink("injections.csv", src / "summary.csv")
        os.link(src / "injections.csv", src / "states" / "copy.csv")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    return cli


def test_the_check_and_the_write_name_no_path(tmp_path, monkeypatch, capsys):
    """Every system call of the check and the write takes one name relative
    to a directory descriptor, never a path: the length of the destination
    path cannot matter to any of them. A new run, then the same run again."""
    from fim.core import results_store
    names = {"lstat": (0,), "stat": (0,), "open": (0,), "mkdir": (0,),
             "rename": (0, 1), "replace": (0, 1), "unlink": (0,), "rmdir": (0,),
             "readlink": (0,), "access": (0,), "listdir": (0,), "scandir": (0,),
             "symlink": (1,), "link": (0, 1), "chmod": (0,), "utime": (0,)}
    paths = []
    recording = []

    def spy(fn, which):
        def call(*args, **kw):
            if recording:
                for i in which:
                    if i < len(args) and isinstance(args[i], (str, bytes, os.PathLike)) \
                            and os.sep in os.fsdecode(args[i]):
                        paths.append((fn.__name__, os.fsdecode(args[i])))
            return fn(*args, **kw)
        return call
    for name, which in names.items():
        monkeypatch.setattr(os, name, spy(getattr(os, name), which))

    def during(method):
        def run(self, *a):
            recording.append(True)
            try:
                return method(self, *a)
            finally:
                recording.pop()
        return run
    monkeypatch.setattr(results_store._FetchPlan, "check",
                        during(results_store._FetchPlan.check))
    monkeypatch.setattr(results_store._FetchPlan, "write",
                        during(results_store._FetchPlan.write))
    runs = tmp_path / "runs"
    for text in ("first", "second"):
        cli = _full_run(tmp_path, text)
        assert main(cli + ["fetch", CID, str(runs)]) == 0, capsys.readouterr().err
        assert (runs / CID / "states" / "copy.csv").read_text() == text
    assert paths == []


def test_a_destination_that_cannot_be_opened_is_reached_by_its_path(
        tmp_path, monkeypatch, capsys):
    """Where the destination itself cannot be opened, the fetch names the
    run by the destination path the user gave, as main does, and restores
    it the same."""
    from fim.core import results_store
    real = results_store._open_dir

    def refuse_the_destination(name, follow=False, **at):
        if follow:
            raise PermissionError(errno.EACCES, "Permission denied", name)
        return real(name, follow, **at)
    monkeypatch.setattr(results_store, "_open_dir", refuse_the_destination)
    runs = tmp_path / "runs"
    for text in ("first", "second"):
        cli = _full_run(tmp_path, text)
        assert main(cli + ["fetch", CID, str(runs)]) == 0, capsys.readouterr().err
        assert (runs / CID / "injections.csv").read_text() == text
        assert os.readlink(runs / CID / "summary.csv") == "injections.csv"
        assert (runs / CID / "states" / "injection_0001" / "state.json").read_text() == text


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_an_empty_directory_without_search_permission_is_refreshed(tmp_path, capsys):
    """An empty directory of the run with read permission only (0444) is
    opened as main opens it when the search-only open is refused, so the
    fetch restores every file of the run, not only those before it."""
    src = tmp_path / "source"
    (src / "states").mkdir(parents=True)
    for f in ("injections.csv", "summary.json"):
        (src / f).write_text("archive")
    cli = ["results", "--store", f"file://{tmp_path / 'store'}"]
    assert main(cli + ["push", CID, str(src)]) == 0
    runs = tmp_path / "runs"
    run = runs / CID
    (run / "states").mkdir(parents=True)
    for f in ("injections.csv", "summary.json"):
        (run / f).write_text("local")
    (run / "states").chmod(0o444)
    try:
        assert main(cli + ["fetch", CID, str(runs)]) == 0, capsys.readouterr().err
    finally:
        (run / "states").chmod(0o755)
    assert (run / "injections.csv").read_text() == "archive"
    assert (run / "summary.json").read_text() == "archive"


@pytest.mark.skipif(sys.platform != "darwin", reason="fgetattrlist is macOS")
def test_the_stored_name_comes_without_the_path(tmp_path):
    """_fd_name gives the stored spelling of a directory opened by another
    case, where the file system ignores case; it reads no path, so a run
    whose path reaches PATH_MAX is told apart as a short one is."""
    from fim.core.results_store import _fd_name
    (tmp_path / "Run1").mkdir()
    if not (tmp_path / "run1").exists():
        pytest.skip("case-sensitive file system")
    fd = os.open(tmp_path / "run1", os.O_RDONLY)
    try:
        assert _fd_name(fd) == "Run1"
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform != "darwin" or os.geteuid() == 0,
                    reason="F_GETPATH and directory modes, macOS non-root")
def test_a_refetch_needs_no_whole_path_for_the_spelling(tmp_path, monkeypatch, capsys):
    """When F_GETPATH cannot return the run's whole path (ENOSPC at
    PATH_MAX) and the destination cannot be listed (0333), the stored name
    still comes from the kernel and the refetch restores the run."""
    import fcntl
    if not _case_insensitive(tmp_path):
        pytest.skip("case-sensitive file system")
    real = fcntl.fcntl

    def no_room(fd, cmd, arg=0):
        if cmd == getattr(fcntl, "F_GETPATH", None):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, cmd, arg)
    monkeypatch.setattr(fcntl, "fcntl", no_room)
    runs = tmp_path / "runs"
    runs.mkdir()
    runs.chmod(0o333)
    try:
        for text in ("first", "second"):
            cli = _full_run(tmp_path, text)
            assert main(cli + ["fetch", CID, str(runs)]) == 0, capsys.readouterr().err
            assert (runs / CID / "injections.csv").read_text() == text
    finally:
        runs.chmod(0o755)
