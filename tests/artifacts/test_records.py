# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Records, keys, hashing and the store."""
import hashlib
import json
import os
from time import time_ns

import pytest

from fim.core.artifacts import (ContentHasher, InputFingerprint, InputRecord,
                                LocalArtifactStore, RECORD_FILE)
from fim.core.artifacts.records import RECORD_VERSION, RecordVersionError, canonical_json
from fim.core.artifacts.store import read_record
from tests.artifacts.conftest import make_service


def _record(kind="golden", parent="3f9a0c1e77b2d4a8", **extra):
    fps = [InputFingerprint("execution_setup", "num_cores", "5"),
           InputFingerprint("build_output", "program_elf", "sha256:aa")]
    fps += [InputFingerprint(*t) for t in extra.get("more", [])]
    return InputRecord(kind, tuple(fps), parent)


def test_every_published_artifact_has_a_record(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    repo.build(svc)
    build_rec = svc.store.build_record(repo.root / "build" / "zephyr_pi", "qemu-bare")
    assert build_rec == svc.record("build", repo.request())
    gdir = repo.measure(svc)
    assert read_record(gdir / RECORD_FILE) == svc.record("golden", repo.request())
    ck = svc.record("checkpoint", repo.request())
    cdir = svc.store.publish_checkpoint("zephyr_pi", gdir.name, ck, lambda d: None)
    assert read_record(cdir / RECORD_FILE) == ck
    # A failed publish leaves neither a Golden nor a Record behind.
    other = InputRecord("golden", (InputFingerprint("measurement", "measurement_version", "9"),), "x")

    def boom(_):
        raise RuntimeError("measurement crashed")
    with pytest.raises(RuntimeError):
        svc.store.publish_golden("zephyr_pi", other, boom)
    assert not svc.store.golden_dir("zephyr_pi", other.key).exists()
    assert not [p for p in (repo.root / "golden" / "zephyr_pi").iterdir() if p.name.startswith(".tmp")]


def test_record_key_is_the_hash_of_fingerprints_and_parent():
    rec = _record()
    payload = canonical_json({"fingerprints": [f.to_dict() for f in sorted(rec.fingerprints)],
                              "parent_key": rec.parent_key})
    full = hashlib.sha256(payload).hexdigest()
    assert rec.key_full == "sha256:" + full
    assert rec.key == full[:16]
    # created_by, neutral entries and the version field are not part of the key.
    later = InputRecord("golden", rec.fingerprints, rec.parent_key,
                        created_by={"hfim_core": "9.9.9"}, neutral={"machine": "lab"})
    assert later.key == rec.key
    assert _record(parent="other").key != rec.key
    with pytest.raises(RecordVersionError):
        InputRecord.from_dict({**rec.to_dict(), "record_version": RECORD_VERSION + 1})
    with pytest.raises(RecordVersionError):
        InputRecord.from_dict({**rec.to_dict(), "record_version": RECORD_VERSION - 1})


def test_same_record_same_key_anywhere(tmp_path):
    rec = _record()
    shuffled = InputRecord("golden", tuple(reversed(rec.fingerprints)), rec.parent_key)
    assert shuffled.key == rec.key
    a, b = tmp_path / "a" / RECORD_FILE, tmp_path / "elsewhere" / "deep" / RECORD_FILE
    for p in (a, b):
        p.parent.mkdir(parents=True)
        p.write_bytes(rec.to_json())
    assert read_record(a).key == read_record(b).key == rec.key
    assert json.loads(a.read_bytes())["record_key_full"] == rec.key_full


def test_mtime_alone_does_not_change_a_fingerprint(tmp_path):
    f = tmp_path / "main.c"
    f.write_text("int x;\n")
    first = ContentHasher().hash_file(f)
    st = f.stat()
    os.utime(f, ns=(st.st_atime_ns + 10**10, st.st_mtime_ns + 10**10))
    assert ContentHasher().hash_file(f) == first
    # The same bytes rewritten (git checkout) give the same fingerprint too.
    f.write_text("int x;\n")
    assert ContentHasher().hash_file(f) == first


def test_a_cache_hit_never_decides_alone(repo, svc, monkeypatch):
    repo.build(svc)
    repo.measure(svc)
    # Exercise reuse after the filesystem timestamp window has elapsed.
    monkeypatch.setattr("fim.core.artifacts.hashing.time_ns", lambda: time_ns() + 3_000_000_000)
    hasher = ContentHasher()
    warm = make_service(repo, hasher=hasher)
    assert warm.plan(repo.request()).kinds() == [("build", "reuse"), ("golden", "reuse")]
    # Every file now hits the cache. A stored Build Record that differs in
    # one value is still Stale: the verdict compares fingerprints, a hit
    # only saved reading the file.
    path = LocalArtifactStore.build_record_path(repo.root / "build" / "zephyr_pi", "qemu-bare")
    data = json.loads(path.read_bytes())
    for f in data["fingerprints"]:
        if f["name"].endswith("main.c"):
            f["value"] = "sha256:recorded-before-the-edit"
    path.write_bytes(canonical_json(data))
    misses = hasher.misses
    plan = warm.plan(repo.request())
    assert hasher.misses == misses, "every Input came from the cache"
    assert plan.action("build").kind == "build"
    assert plan.action("build").verdict.status == "stale"
    assert "main.c" in plan.action("build").verdict.sentence()


def test_rewrite_in_one_filesystem_tick_is_not_cached(tmp_path, monkeypatch):
    path = tmp_path / "sd.img"
    cache = tmp_path / "hash-cache.json"
    path.write_bytes(b"GPT-1")
    stat = path.stat()
    real_stat = type(path).stat

    def same_tick_stat(candidate, *args, **kwargs):
        if candidate == path:
            return stat
        return real_stat(candidate, *args, **kwargs)

    monkeypatch.setattr(type(path), "stat", same_tick_stat)
    tick = max(stat.st_mtime_ns, stat.st_ctime_ns)
    monkeypatch.setattr("fim.core.artifacts.hashing.time_ns", lambda: tick)
    hasher = ContentHasher(cache)
    first = hasher.hash_file(path)
    hasher.save()
    path.write_bytes(b"GPT-2")
    expected = "sha256:" + hashlib.sha256(b"GPT-2").hexdigest()
    assert first != expected
    assert hasher.hash_file(path) == expected
    # Even after this tick expires, the old on-disk cache cannot supply GPT-1.
    tick += 3_000_000_000
    assert ContentHasher(cache).hash_file(path) == expected
