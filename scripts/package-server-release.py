#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""Build a server release feed locally. Publication is a separate operation."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fim.core.artifacts.hashing import hex_file
from fim.install.remote import git_env
from fim.provision import Refused
from fim.provision.catalog import (
    _IMAGE, _RELEASE_ID, _VERSION, _check_compatibility, _check_url, _wheel_version,
)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], env=git_env())


def source(repo, directory, core_version):
    repo = repo.resolve()
    commit = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "diff", "--no-ext-diff", "--quiet", "HEAD", "--")
    prefix = git(repo, "rev-parse", "--show-prefix").decode().rstrip("\n")
    origin_commit = commit
    if prefix:
        if prefix != "server/":
            raise ValueError(f"unexpected package directory inside checkout: {prefix}")
        tree = git(repo, "rev-parse", f"{commit}:server").decode().strip()
        # Give the installer a standalone, reproducible checkout of server/ only.
        # Include the source revision so the package can be traced to its monorepo.
        identity = "HFIM Release <release@hfim.invalid> 0 +0000"
        record = (f"tree {tree}\nauthor {identity}\ncommitter {identity}\n\n"
                  f"Server package from {origin_commit}\n").encode()
        commit = subprocess.check_output(
            ["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
            input=record, env=git_env()).decode().strip()
    manifest = yaml.safe_load(git(repo, "show", f"{commit}:manifest.yaml"))
    _check_compatibility(manifest, core_version)
    name, version = manifest["name"], str(manifest["version"])
    if name not in ("hfim-server", "hfim-sdk") and not (
            isinstance(name, str) and name.startswith("hfim-sim-") and name.replace("-", "").isalnum()):
        raise ValueError(f"unsupported release source {name!r}")
    if not _VERSION.fullmatch(version):
        raise ValueError(f"invalid {name} version {version!r}")
    pack = directory / (name + ".pack")
    # Include the specified commit and all objects in its tree. Excluding
    # parents keeps the existing Git identity without distributing history.
    objects = git(repo, "rev-list", "--objects", "--no-object-names", "--max-count=1", commit)
    with pack.open("xb") as handle:
        subprocess.run(["git", "-C", str(repo), "pack-objects", "--threads=1",
                        "--no-reuse-delta", "--no-reuse-object", "--stdout"],
                       input=objects, stdout=handle, check=True, env=git_env())
    spec = {"version": version, "commit": commit, "url": pack.name, "sha256": hex_file(pack)}
    if prefix:
        spec.update(source_commit=origin_commit, source_path=prefix.rstrip("/"))
    return name, spec


def write_json(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def publish(args):
    if not _RELEASE_ID.fullmatch(args.release):
        raise ValueError("release must be a lowercase Docker tag of up to 100 characters")
    if not _IMAGE.fullmatch(args.image):
        raise ValueError("image must be a registry repository pinned by @sha256:<64 hex digits>")
    if args.manifest_url and not _check_url(args.manifest_url).startswith("https://"):
        raise ValueError("--manifest-url requires an immutable HTTPS URL")
    root = args.output.resolve()
    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".release-") as tmp:
        tmp = Path(tmp)
        staged = tmp / args.release
        staged.mkdir()
        wheel = staged / args.wheel.name
        shutil.copyfile(args.wheel, wheel)
        version = _wheel_version(wheel)
        if not _VERSION.fullmatch(version or "") or not wheel.name.startswith(f"hfim-{version}-") or not wheel.name.endswith(".whl"):
            raise ValueError("HFIM wheel name and metadata must identify one release")
        server_name, server = source(args.server, staged, version)
        sdk_name, sdk = source(args.sdk, staged, version)
        if (server_name, sdk_name) != ("hfim-server", "hfim-sdk"):
            raise ValueError("--server and --sdk must point to the matching packages")
        sims = {}
        for repo in args.simulator:
            name, spec = source(repo, staged, version)
            if not name.startswith("hfim-sim-"):
                raise ValueError(f"{name} is not a simulator")
            sims[name] = spec
        manifest = {"schema": 1, "release": args.release, "image": args.image,
                    "core": {"version": version, "wheel": {"url": wheel.name, "sha256": hex_file(wheel)}},
                    "server": server, "sdk": sdk, "simulators": sims}
        write_json(staged / "release.json", manifest)
        digest = hex_file(staged / "release.json")
        final = releases / args.release
        try:
            staged.rename(final)
        except OSError:
            if not final.is_dir() or hex_file(final / "release.json") != digest:
                raise ValueError(f"{args.release} already exists with other content") from None
            for expected in staged.iterdir():
                if hex_file(final / expected.name) != hex_file(expected):
                    raise ValueError(f"existing release asset differs: {expected.name}")
        stable = tmp / "stable.json"
        url = args.manifest_url or f"releases/{args.release}/release.json"
        write_json(stable, {"schema": 1, "manifest": {"url": url, "sha256": digest}})
        os.replace(stable, root / "stable.json")
    print(f"{args.release}  {digest}  {final}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("output", "wheel", "server", "sdk"):
        parser.add_argument("--" + flag, type=Path, required=True)
    parser.add_argument("--simulator", type=Path, action="append", default=[])
    parser.add_argument("--release", required=True, help="unique immutable release ID")
    parser.add_argument("--image", required=True, help="verified OCI image digest reference")
    parser.add_argument("--manifest-url", help="published HTTPS URL of immutable release.json")
    try:
        publish(parser.parse_args())
    except (Refused, ValueError, OSError, KeyError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        sys.exit(f"could not package server release: {exc}")
