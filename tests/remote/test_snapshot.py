# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Snapshot and its scenarios."""
import re
import subprocess
from pathlib import Path

import pytest

from fim.remote.preflight import PreflightError, PreflightService
from fim.remote.snapshot import GENERATED_PATHS, default_input_files

from .conftest import adapter_entry

FIM = Path(__file__).resolve().parents[2] / "fim"


def _snapshot(repo, name="c"):
    return PreflightService(repo.root).run(repo.path(name)).snapshot


def _as_input_set(repo, name="c"):
    """The input set inside the repository, as fim.core.artifacts names it."""
    root = repo.root.resolve()
    out = set()
    for f in default_input_files(repo.path(name)):
        f = Path(f).resolve()
        try:
            rel = f.relative_to(root).as_posix()
        except ValueError:
            continue
        if not any(rel == g or rel.startswith(g + "/") for g in GENERATED_PATHS):
            out.add(rel)
    return out


def test_snapshot_equals_the_input_set(repo):
    fl = repo.write("faultlists/replay.csv", "injection_id,instruction_count\n1,100\n")
    repo.write("logs/old.csv", "x\n")
    repo.campaign(faultlist_csv="faultlists/replay.csv", output_dir="results/app")
    snap = _snapshot(repo)
    paths = set(snap.manifest.paths())
    assert paths == _as_input_set(repo)
    assert "faultlists/replay.csv" in paths and fl.is_file()
    expected = {"campaigns/c.yaml", "hfim.yaml", "board.yaml", "benchmarks/app/src/main.c",
                "campaigns/app/app.yaml", "benchmarks/common/fim.c", "tools/build_all.sh",
                "tools/Dockerfile.build"}
    assert expected <= paths
    for p in paths:
        assert not any(p == g or p.startswith(g + "/") for g in GENERATED_PATHS), p
    # Each entry: path, mode, size, content hash of that file.
    e = {x.path: x for x in snap.manifest.entries}["tools/build_all.sh"]
    assert e.mode == 0o755 and e.size == (repo.root / "tools/build_all.sh").stat().st_size
    assert snap.identity.manifest_hash == snap.manifest.hash


def test_no_build_output_and_no_golden_in_the_snapshot(repo):
    golden = repo.ready()                       # a Build and a Golden on disk
    assert (repo.root / repo.elf).is_file() and golden.is_dir()
    repo.write("results/old_campaign/injections.csv", "x\n")
    paths = _snapshot(repo).manifest.paths()
    assert not [p for p in paths if p.startswith(("build/", "golden/", "results/"))]
    assert not [p for p in paths if p.endswith((".elf", ".img", "trace.json"))]


def test_input_file_outside_the_repository_refused(repo, tmp_path, gateway, member,
                                                   monkeypatch):
    outside = tmp_path / "shared"
    outside.mkdir()
    (outside / "util.c").write_text("int u;\n")
    repo.template["build_inputs"] = ["benchmarks/common", "../shared"]
    repo.write_template()
    with pytest.raises(PreflightError) as e:
        PreflightService(repo.root).run(repo.path())
    assert "outside the repository" in str(e.value) and "shared" in str(e.value)
    # Through the command: refused before any request.
    from fim.remote.commands import run_remote
    member.write_servers({"lab": adapter_entry("direct", gateway, member)})
    out = []
    assert run_remote("lab", str(repo.path()), [], out=out.append) == 1
    assert gateway.requests == []
    assert "refused before any file was sent" in "\n".join(out)


@pytest.mark.parametrize("key,value", [
    ("elf_path", "/abs/build/app/zephyr.elf"),
    ("faultlist_csv", "../elsewhere/replay.csv"),
    ("output_dir", "/srv/results"),
    ("board_spec", "../board.yaml"),
])
def test_absolute_or_escaping_path_setting_refused(key, value, repo, gateway, member,
                                                   monkeypatch):
    from fim.remote.commands import run_remote
    repo.campaign(**{key: value})
    member.write_servers({"lab": adapter_entry("direct", gateway, member)})
    out = []
    assert run_remote("lab", str(repo.path()), [], out=out.append) == 1
    text = "\n".join(out)
    assert f"{key}: {value}" in text
    assert ("is absolute" in text) if value.startswith("/") else ("outside the repository" in text)
    assert gateway.requests == []


def test_every_hash_from_the_content_hasher():
    """No hashing code under fim/remote/: every content hash comes from
    fim.core.artifacts (ContentHasher, hash_bytes), as every Input
    Fingerprint does."""
    bad = []
    for py in (FIM / "remote").rglob("*.py"):
        for n, line in enumerate(py.read_text().splitlines(), 1):
            if re.search(r"\bhashlib\b|\bsha256\(|\bmd5\(|\bblake2|\bzlib\.crc32", line):
                bad.append(f"{py.relative_to(FIM.parent)}:{n}: {line.strip()}")
    assert bad == []
    text = (FIM / "remote" / "snapshot.py").read_text()
    assert "ContentHasher" in text and "from fim.core.artifacts" in text
    assert "ContentHasher" in (FIM / "remote" / "fetch.py").read_text()


def _git(root, *args):
    subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t", "HOME": str(root), "PATH": "/usr/bin:/bin"})


def test_git_ignored_file_in_a_benchmark_is_sent(repo):
    """git does not choose files: a file git ignores inside the benchmark
    directory is Benchmark Source, so it is sent. Uncommitted edits are
    sent, and the Snapshot Identity says dirty."""
    repo.write(".gitignore", "build/\ngolden/\nresults/\nlogs/\n.hfim/\nbenchmarks/app/src/gen.h\n")
    _git(repo.root, "init", "-q")
    _git(repo.root, "add", "-A")
    _git(repo.root, "commit", "-q", "-m", "fixture")
    clean = _snapshot(repo)
    assert clean.identity.dirty is False and re.fullmatch(r"[0-9a-f]{40}", clean.identity.git_commit)
    repo.write("benchmarks/app/src/gen.h", "#define GEN 1\n")
    snap = _snapshot(repo)
    assert "benchmarks/app/src/gen.h" in snap.manifest.paths()
    assert snap.identity.dirty is False          # ignored files do not dirty the tree
    repo.write("benchmarks/app/src/main.c", "int main(void) { return 1; }\n")
    edited = _snapshot(repo)
    assert edited.identity.dirty is True
    assert edited.manifest.hash != snap.manifest.hash


def test_undeclared_shared_file_is_not_sent(repo):
    """A file the template build reads but hfim.yaml does not declare in
    build_inputs is not in the Snapshot: the Server build then fails and
    names it, which makes the undeclared input visible."""
    repo.write("tools/patches/fix.patch", "--- a\n+++ b\n")
    paths = _snapshot(repo).manifest.paths()
    assert "tools/patches/fix.patch" not in paths
    repo.template["build_inputs"].append("tools/patches")
    repo.write_template()
    assert "tools/patches/fix.patch" in _snapshot(repo).manifest.paths()


def test_absolute_elf_path_refused_before_any_file_is_sent(repo, gateway, member,
                                                           monkeypatch):
    elf = repo.root / repo.elf
    repo.campaign(elf_path=str(elf))
    from fim.remote.commands import run_remote
    member.write_servers({"lab": adapter_entry("direct", gateway, member)})
    out = []
    assert run_remote("lab", str(repo.path()), [], out=out.append) == 1
    assert any(f"elf_path: {elf} is absolute" in line for line in out)
    assert not any(r["method"] == "PUT" for r in gateway.requests)
    assert gateway.requests == []


def test_snapshot_identity_ignores_git_pointers_in_the_environment(repo, tmp_path, monkeypatch):
    """A caller with GIT_DIR and GIT_INDEX_FILE set (a pre-commit hook, an
    editor) still gets the identity of the campaign repository."""
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    _git(repo.root, "init", "-q")
    _git(repo.root, "add", "-A")
    _git(repo.root, "commit", "-q", "-m", "fixture")
    expected = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo.root), text=True,
                              capture_output=True, env={"PATH": "/usr/bin:/bin"}).stdout.strip()
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    assert _snapshot(repo).identity.git_commit == expected
