# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server Releases: one exact hfim and hfim-server pair, side by side.

Managed installs take their core wheel, server package and image from one
release manifest. Source installs pair the running CLI with the supplied
server checkout.

A release is a new venv under /opt/hfim/releases/<Release Id>/ (native) or
a Server Image tagged with the Release Id (docker). It never changes after
it is staged.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple

from fim.provision import Refused
from fim.provision.plan import RELEASES_DIR


@dataclass(frozen=True)
class ReleaseSelection:
    core: str
    server: str
    python: Optional[str]           # interpreter path, native form
    python_version: Optional[str]   # "3.11", native form
    form: str
    identity: Optional[str] = None  # the Core Identity, when it is not `core`
    source: Optional[str] = None    # where the stager installs hfim from

    catalog_id: Optional[str] = None
    manifest_sha256: Optional[str] = None
    image: Optional[str] = None

    @property
    def release_id(self) -> str:
        if self.catalog_id:
            return self.catalog_id
        tail = f"py{self.python_version}" if self.form == "native" else "image"
        return f"core-{self.identity or self.core}+server-{self.server}+{tail}"

    @property
    def venv(self) -> str:
        return f"{RELEASES_DIR}/{self.release_id}/venv"


def select_release(core_version: str, package, form: str,
                   python: Optional[str] = None,
                   python_version: Optional[str] = None,
                   identity: Optional[str] = None,
                   source: Optional[str] = None, catalog=None) -> ReleaseSelection:
    """Choose the pair, or refuse before any change."""
    if not package.accepts_core(core_version):
        raise Refused(
            f"{package.name}@{package.version} runs with hfim {package.core}, "
            f"and this hfim is {core_version}",
            fix=f"hfim update v<a version in {package.core}>, or check out the "
                f"hfim-server release made for {core_version}, then run this again")
    return ReleaseSelection(core=core_version, server=package.version,
                            python=python if form == "native" else None,
                            python_version=python_version if form == "native" else None,
                            form=form,
                            identity=identity if identity and identity != core_version else None,
                            source=source,
                            catalog_id=catalog.release if catalog else None,
                            manifest_sha256=catalog.manifest_sha256 if catalog else None,
                            image=catalog.image if catalog and form == "docker" else None)


def core_spec(version: str) -> str:
    """What the stager installs hfim from: what `hfim update` installs."""
    from fim.install.remote import core_requirement
    return core_requirement(f"v{version}")


def running_core() -> Tuple[str, str, str]:
    """(version, Core Identity, install source) of the hfim that runs.

    A release is installed as `hfim update` installs it. A checkout that
    is not that tag (a branch, local changes) has a Core Identity with its
    source hash, and the release installs that checkout, so a Server can
    run a branch.
    """
    import fim
    from fim.remote.preflight import core_identity
    identity = core_identity()
    if identity == fim.__version__:
        return fim.__version__, identity, core_spec(fim.__version__)
    return fim.__version__, identity, str(Path(fim.__file__).resolve().parents[1])


def image_tag(release_id: str) -> str:
    """The Server Image tag of a docker release: a tag has no "+"."""
    return "hfim-server:" + release_id.replace("+", "_")


VERIFY_IMPORTS = "import fim, hfim_server; print(fim.__version__)"


class ReleaseStager:
    """Makes a release, installs the exact pair, checks the imports.

    A staged release that exists and verifies is reused with no network,
    which is what makes a Rollback by `hfim update v<old>` and `hfim server
    update` fast.
    """

    def __init__(self, privilege, form_adapter, hasher=None):
        self.privilege = privilege
        self.form = form_adapter
        self.hasher = hasher

    def verify(self, selection: ReleaseSelection) -> bool:
        return self.form.verify_release(selection)

    def stage(self, selection: ReleaseSelection, package, lock) -> Dict:
        existing = lock.release(selection.release_id)
        if existing and existing.get("state") in ("staged", "active", "previous") \
                and self.verify(selection):
            existing["reused"] = True
            return existing
        content = self.form.stage_release(selection, package,
                                          selection.source or core_spec(selection.core))
        if not self.verify(selection):
            raise Refused(f"the staged release {selection.release_id} does not import "
                          "fim and hfim_server from itself",
                          fix="read the install output above; the Active Release is unchanged")
        entry = {
            "id": selection.release_id, "core": selection.core,
            "core_identity": selection.identity or selection.core,
            "server": selection.server, "python": selection.python,
            "python_version": selection.python_version,
            "staged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "state": "staged",
        }
        if selection.manifest_sha256:
            entry["manifest_sha256"] = selection.manifest_sha256
            python = (["docker", "run", "--rm", "--network", "none", selection.image, "python3"]
                      if selection.image else
                      [str(self.privilege.path(selection.venv) / "bin/python3")])
            marker = "HFIM_MEASUREMENT_VERSION="
            measured = self.privilege.run(python + [
                "-I", "-c", "from fim.core.artifacts import MEASUREMENT_VERSION; "
                f"print('{marker}' + str(MEASUREMENT_VERSION))"])
            values = [line[len(marker):] for line in measured.stdout.splitlines()
                      if line.startswith(marker)]
            if measured.returncode or len(values) != 1 or not values[0].isdecimal():
                raise Refused(f"cannot determine the measurement version of {selection.release_id}")
            entry["measurement"] = int(values[0])
        entry.update(content)
        lock.put_release(entry)
        return entry


def prune_releases(lock, keep: int = 3) -> list:
    """Keep the last `keep` releases, never the active or the previous one."""
    keepers = {lock.data.get("active"), lock.data.get("previous")}
    candidates = [r for r in lock.data["releases"]
                  if r["id"] not in keepers and r.get("state") != "pruned"]
    candidates.sort(key=lambda r: r.get("staged_at") or "")
    room = max(0, keep - len([k for k in keepers if k]))
    pruned = candidates[:max(0, len(candidates) - room)]
    for r in pruned:
        r["state"] = "pruned"
    return [r["id"] for r in pruned]


@dataclass(frozen=True)
class LockedRelease:
    """A release the Server Lock already records (the target of a Rollback)."""
    release_id: str
    core: str = ""
    image: Optional[str] = None

    @property
    def venv(self) -> str:
        return f"{RELEASES_DIR}/{self.release_id}/venv"


def from_lock(entry: Optional[Dict]) -> Optional[LockedRelease]:
    if not entry:
        return None
    return LockedRelease(entry["id"], str(entry.get("core") or ""), entry.get("image"))
