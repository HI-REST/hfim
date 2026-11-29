# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Resolve one server release from a trusted catalog into a verified local cache."""
from __future__ import annotations

import shutil
import json
import os
import re
import subprocess
import tempfile
import zipfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path
from typing import Dict
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

import yaml

from fim.core.simulator_manifest import SimulatorManifestError, core_in_range, read_package_file
from fim.install.remote import git_env
from fim.core.artifacts.hashing import hex_bytes, hex_file
from fim.provision import Refused

_DIGEST = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_RELEASE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_IMAGE = re.compile(r"(?:[a-z0-9][a-z0-9.:-]*/)+[a-z0-9][a-z0-9._-]*@sha256:[0-9a-f]{64}")
_METADATA_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class CatalogRelease:
    release: str
    version: str
    manifest_sha256: str
    root: Path
    wheel: Path
    server: Path
    sdk: Path
    simulators: Dict[str, Path]
    image: str


def _check_url(url):
    parts = urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if parts.username or parts.password or not (
        (parts.scheme == "https" and parts.hostname) or (parts.scheme == "http" and local)
        or (parts.scheme == "file" and not parts.netloc and parts.path.startswith("/"))
    ):
        raise Refused("release catalog requires HTTPS, a local file, or loopback HTTP")
    return url


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        if urlsplit(req.full_url).scheme == "https" and urlsplit(newurl).scheme != "https":
            raise Refused("release download redirected away from HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url):
    try:
        return build_opener(_Redirect()).open(_check_url(url), timeout=60)
    except (URLError, OSError, ValueError) as exc:
        raise Refused(f"cannot read release asset {urlsplit(url).path}: {exc}") from exc


def _metadata(url):
    with _open(url) as response:
        blob = response.read(_METADATA_LIMIT + 1)
    if len(blob) > _METADATA_LIMIT:
        raise Refused("release metadata exceeds the size limit")
    return blob


def _object(raw):
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise Refused(f"invalid server release JSON: {exc}") from exc
    if not isinstance(obj, dict) or type(obj.get("schema")) is not int or obj["schema"] != 1:
        raise Refused("unsupported server release schema")
    return obj


def _field(obj, key, pattern):
    value = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refused(f"invalid server release field {key!r}")
    return value


def _check_compatibility(manifest, version):
    requirement = manifest.get("core")
    if not requirement:
        return
    try:
        compatible = core_in_range(requirement, version)
    except SimulatorManifestError as exc:
        raise Refused(f"invalid core version range in {manifest.get('name')}: {exc}") from exc
    if not compatible:
        raise Refused(f"{manifest['name']} requires core {requirement}; release has {version}")


def _asset(obj, nested=False):
    pattern = re.compile(r"(?:[a-zA-Z0-9][a-zA-Z0-9._-]*/)*[a-zA-Z0-9][a-zA-Z0-9._-]*") if nested else _NAME
    return _field(obj, "url", pattern), _field(obj, "sha256", _DIGEST)


def _git(checkout, *args, stdin=None):
    reply = subprocess.run(["git", "--no-optional-locks", "-C", str(checkout), *args], stdin=stdin,
                           capture_output=True, text=True, env=git_env())
    if reply.returncode:
        raise Refused(f"cannot verify release checkout {checkout.name}: "
                      f"{reply.stderr.strip() or 'tracked content differs'}")
    return reply.stdout.strip()


def _fetch(url, dest, expected):
    with _open(url) as src, dest.open("xb") as output:
        shutil.copyfileobj(src, output, length=1024 * 1024)
    if hex_file(dest) != expected:
        raise Refused(f"SHA-256 mismatch for {dest.name}")


def _wheel_version(path):
    try:
        with zipfile.ZipFile(path) as archive:
            records = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            if len(records) == 1:
                message = BytesParser().parsebytes(archive.read(records[0]))
                if message["Name"] == "hfim":
                    return message["Version"]
    except (zipfile.BadZipFile, OSError) as exc:
        raise Refused(f"invalid HFIM wheel: {exc}") from exc
    raise Refused("release asset is not an HFIM wheel")


def _checkout(path, pack, commit):
    path.mkdir()
    _git(path, "init", "--quiet", "--template=")
    with pack.open("rb") as data:
        _git(path, "index-pack", "--stdin", stdin=data)
    # The pack deliberately omits all parent commits, as in a depth-one clone.
    (path / ".git" / "shallow").write_text(commit + "\n")
    _git(path, "checkout", "--quiet", "--detach", commit)
    _git(path, "fsck", "--full", "--no-reflogs")


def _resolve(root, digest, manifest_url=None):
    raw = (root / "release.json").read_bytes()
    if hex_bytes(raw) != digest:
        raise Refused("server release manifest SHA-256 mismatch")
    data = _object(raw)
    release = _field(data, "release", _RELEASE_ID)
    image = _field(data, "image", _IMAGE)
    version = _field(data.get("core"), "version", _VERSION)
    sims = data.get("simulators")
    if not isinstance(sims, dict) or any(not re.fullmatch(r"hfim-sim-[a-z0-9][a-z0-9.-]*", k)
                                         for k in sims):
        raise Refused("invalid server release simulator map")
    assets = root / "assets"
    creating = manifest_url is not None
    if creating:
        assets.mkdir()
    def asset(spec):
        name, expected = _asset(spec)
        dest = assets / name
        if creating:
            _fetch(urljoin(manifest_url, name), dest, expected)
        elif not dest.is_file() or hex_file(dest) != expected:
            raise Refused(f"cached release asset {name} fails its SHA-256 check")
        return dest

    wheel = asset(data["core"].get("wheel"))
    if not wheel.name.endswith(".whl") or _wheel_version(wheel) != version:
        raise Refused("HFIM wheel version differs from the release manifest")
    packages = {"hfim-server": data.get("server"), "hfim-sdk": data.get("sdk"), **sims}
    for name, spec in packages.items():
        package_version = _field(spec, "version", _VERSION)
        commit = _field(spec, "commit", re.compile(r"[0-9a-f]{40}"))
        pack = asset(spec)
        checkout = root / name
        if creating:
            _checkout(checkout, pack, commit)
        else:
            if _git(checkout, "rev-parse", "HEAD") != commit:
                raise Refused(f"cached {name} checkout differs from pinned commit")
            _git(checkout, "diff", "--no-ext-diff", "--quiet", "HEAD", "--")
        manifest = read_package_file(checkout / "manifest.yaml")
        if not isinstance(manifest, dict) or (manifest.get("name"), str(manifest.get("version"))) != (name, package_version):
            raise Refused(f"{name} checkout name or version differs from the release manifest")
        _check_compatibility(manifest, version)
    return CatalogRelease(release, version, digest, root, wheel, root / "hfim-server",
                          root / "hfim-sdk", {k: root / k for k in sims}, image)


def _pin_id(cache, release_id, digest, *, create):
    index = cache / "by-id"
    link = index / release_id
    expected = "../" + digest
    if create:
        index.mkdir(exist_ok=True)
        try:
            link.symlink_to(expected)
        except FileExistsError:
            pass
    if os.path.lexists(link) and (not link.is_symlink() or os.readlink(link) != expected):
        raise Refused(f"release ID {release_id} already identifies different bytes")


def cached_release(cache_dir, manifest_sha256):
    """Verify retained bytes and checkout pins, including when offline."""
    if not isinstance(manifest_sha256, str) or not _DIGEST.fullmatch(manifest_sha256):
        raise Refused("invalid cached manifest SHA-256")
    try:
        cache = Path(cache_dir).resolve()
        result = _resolve(cache / manifest_sha256, manifest_sha256)
        _pin_id(cache, result.release, result.manifest_sha256, create=False)
        return result
    except (OSError, yaml.YAMLError) as exc:
        raise Refused(f"cannot use cached server release: {exc}") from exc


@contextmanager
def resolve_release(catalog_url, cache_dir, *, dry_run=False):
    """Resolve stable once. A preview writes only to a temporary workspace."""
    url = str(catalog_url)
    if not urlsplit(url).scheme:
        url = Path(url).resolve().as_uri()
    pointer = _object(_metadata(url))
    reference = pointer.get("manifest")
    digest = _field(reference, "sha256", _DIGEST)
    location = reference.get("url")
    if isinstance(location, str) and location.startswith("https://"):
        manifest_url = _check_url(location)
    else:
        relative, _ = _asset(reference, nested=True)
        manifest_url = urljoin(url, relative)
    cache = Path(cache_dir).resolve()
    dest = cache / digest
    with ExitStack() as cleanup:
        try:
            if dest.is_dir():
                result = cached_release(cache, digest)
            else:
                raw = _metadata(manifest_url)
                if hex_bytes(raw) != digest:
                    raise Refused("server release manifest SHA-256 mismatch")
                release_id = _field(_object(raw), "release", _RELEASE_ID)
                _pin_id(cache, release_id, digest, create=False)
                if not dry_run:
                    cache.mkdir(mode=0o755, parents=True, exist_ok=True)
                temporary = tempfile.TemporaryDirectory(prefix="hfim-release-", dir=None if dry_run else cache)
                stage = Path(cleanup.enter_context(temporary)) / digest
                stage.mkdir()
                (stage / "release.json").write_bytes(raw)
                result = _resolve(stage, digest, manifest_url)
                if not dry_run:
                    try:
                        stage.rename(dest)
                    except OSError:
                        if not dest.is_dir():
                            raise
                    result = cached_release(cache, digest)
            _pin_id(cache, result.release, digest, create=not dry_run)
        except (OSError, yaml.YAMLError) as exc:
            raise Refused(f"cannot prepare server release: {exc}") from exc
        yield result
