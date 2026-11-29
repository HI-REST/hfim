# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A release remains reproducible across previews, installs, pinning and rollback."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from fim.provision import Refused
from fim.provision.catalog import cached_release, resolve_release

IMAGE = "registry.example/hfim/server@sha256:" + "a" * 64
TOOL = Path(__file__).resolve().parents[2] / "scripts/package-server-release.py"


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def repository(path, name, version):
    path.mkdir()
    git(path, "init", "--quiet")
    git(path, "config", "user.name", "Maintainer")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "private-old.txt").write_text("private previous version")
    git(path, "add", ".")
    git(path, "commit", "-qm", "previous")
    git(path, "rm", "private-old.txt")
    (path / "manifest.yaml").write_text(f"name: {name}\nversion: {version}\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "release")
    return path


@pytest.fixture
def feed(tmp_path):
    wheel = tmp_path / "hfim-1.15.5-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as w:
        w.writestr("hfim-1.15.5.dist-info/METADATA", "Metadata-Version: 2.1\nName: hfim\nVersion: 1.15.5\n")
    server = repository(tmp_path / "server", "hfim-server", "1.7.2")
    sdk = repository(tmp_path / "sdk", "hfim-sdk", "1.4.0")
    sim = repository(tmp_path / "sim", "hfim-sim-qemu", "9.2.4")
    root = tmp_path / "feed"
    args = [sys.executable, str(TOOL), "--output", str(root), "--release", "trial-1",
            "--wheel", str(wheel), "--server", str(server), "--sdk", str(sdk),
            "--simulator", str(sim), "--image", IMAGE]
    subprocess.run(args, check=True)
    return root, args, sdk


def test_preview_cache_and_offline_rollback(feed, tmp_path):
    root, args, sdk = feed
    cache = tmp_path / "managed"
    with resolve_release(root / "stable.json", cache, dry_run=True) as release:
        scratch = release.root
        assert not cache.exists()
        assert release.release == "trial-1" and release.version == "1.15.5"
        assert release.image == IMAGE and list(release.simulators) == ["hfim-sim-qemu"]
        assert git(release.sdk, "rev-parse", "HEAD") == git(sdk, "rev-parse", "HEAD")
        assert git(release.sdk, "rev-list", "--all", "--count") == "1"
        for rev in ("HEAD^", "HEAD^:private-old.txt"):
            historical = git(sdk, "rev-parse", rev)
            assert subprocess.run(["git", "-C", str(release.sdk), "cat-file", "-e", historical],
                                  capture_output=True).returncode != 0
    assert not scratch.exists() and not cache.exists()
    with resolve_release(root / "stable.json", cache) as release:
        digest = release.manifest_sha256
        assert release.wheel.is_file() and release.sdk.parent == release.server.parent
    (root / "stable.json").unlink()
    assert cached_release(cache, digest) == release
    (release.sdk / "manifest.yaml").write_text("edited tracked file")
    with pytest.raises(Refused, match="tracked content differs"):
        cached_release(cache, digest)


def test_corrupt_asset_is_refused_without_publishing_a_partial_release(feed, tmp_path):
    root, _, _ = feed
    pack = root / "releases/trial-1/hfim-sdk.pack"
    pack.write_bytes(pack.read_bytes() + b"corrupt")
    cache = tmp_path / "managed"
    with pytest.raises(Refused, match="SHA-256 mismatch for hfim-sdk.pack"):
        with resolve_release(root / "stable.json", cache):
            pytest.fail("corrupt asset accepted")
    assert not list(cache.iterdir())


def test_stable_cannot_reassign_existing_release_id(feed, tmp_path):
    root, args, _ = feed
    cache = tmp_path / "managed"
    with resolve_release(root / "stable.json", cache):
        pass
    bad = subprocess.run(args[:-1] + [IMAGE.replace("a" * 64, "b" * 64)], capture_output=True)
    assert bad.returncode != 0 and b"already exists" in bad.stderr
    path = root / "releases/trial-1/release.json"
    data = json.loads(path.read_text())
    data["image"] = IMAGE.replace("a" * 64, "b" * 64)
    path.write_text(json.dumps(data))
    pointer = json.loads((root / "stable.json").read_text())
    pointer["manifest"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (root / "stable.json").write_text(json.dumps(pointer))
    with pytest.raises(Refused, match="release ID .* different bytes"):
        with resolve_release(root / "stable.json", cache):
            pytest.fail("release alias accepted a different digest")


def test_rejects_plain_http_or_path_escape_before_fetch(tmp_path):
    with pytest.raises(Refused, match="requires HTTPS"):
        with resolve_release("http://example.invalid/stable.json", tmp_path / "cache"):
            pass
    f = tmp_path / "stable.json"
    f.write_text(json.dumps({"schema": 1, "manifest": {"url": "../release.json", "sha256": "0" * 64}}))
    with pytest.raises(Refused, match="invalid server release field 'url'"):
        with resolve_release(f, tmp_path / "cache"):
            pass


def test_concurrent_consumers_share_one_completed_checkout(feed, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    root, _, _ = feed
    cache = tmp_path / "cache"
    def materialize(_):
        with resolve_release(root / "stable.json", cache) as result:
            return result
    with ThreadPoolExecutor(max_workers=2) as workers:
        one, two = workers.map(materialize, range(2))
    assert one == two
    assert (cache / "by-id" / one.release).resolve() == one.root
    assert sorted(item.name for item in cache.iterdir()) == sorted([one.manifest_sha256, "by-id"])


def test_colocated_server_pack_contains_only_server(feed, tmp_path):
    _, args, _ = feed
    mono = repository(tmp_path / "mono", "hfim-server", "1.7.2")
    server = mono / "server"
    server.mkdir()
    git(mono, "mv", "manifest.yaml", "server/manifest.yaml")
    (mono / "core-only.txt").write_text("belongs to the controller")
    git(mono, "add", "core-only.txt")
    git(mono, "commit", "-qm", "colocate server")
    root = tmp_path / "monorepo-feed"
    args[args.index("--server") + 1] = str(server)
    args[args.index("--output") + 1] = str(root)
    subprocess.run(args, check=True)
    subprocess.run(args, check=True)
    manifest = json.loads((root / "releases/trial-1/release.json").read_text())
    spec = manifest["server"]
    assert spec["source_commit"] == git(mono, "rev-parse", "HEAD")
    assert spec["source_path"] == "server"
    with resolve_release(root / "stable.json", tmp_path / "cache") as release:
        assert git(release.server, "rev-parse", "HEAD^{tree}") == git(mono, "rev-parse", "HEAD:server")
        assert not (release.server / "core-only.txt").exists()
