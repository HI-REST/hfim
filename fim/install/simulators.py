# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Simulator packages in the install home.

A release is built from a clone of tag v<version> in $HFIM_HOME/tmp,
removed after the build; the registry keeps its manifest. The
docker form leaves an image in Docker. The native form installs into
$HFIM_NATIVE_ROOT/<name>/<version> (default $HFIM_HOME/sim). A checkout
given with --path is built where it is, for people who develop a package.
A release whose manifest names a prebuilt image (runtime.docker.prebuilt)
downloads that image instead of building it (fim.install.prebuilt), unless
--from-source asks for the build.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from fim.core.simulator_manifest import (
    _env_name, _vtuple, highest_in_range, prebuilt_of, read_package_file,
)
from fim.install import home as H
from fim.install import index as _index
from fim.install.remote import InstallError, by_version, clone_tag, package_url, remote_tags

# The packages `hfim sim install` knows by name, and what each one is, for
# the listing before anything is installed: the built-in copy of the package
# index (fim/install/index.yaml). Once a package is installed its own
# manifest's description is the one printed.
KNOWN: Dict[str, str] = _index.descriptions("simulator")
PREFIX = "hfim-sim-"


def _machine():
    from fim.core import machine_binding
    return machine_binding


def _one_line(text) -> str:
    return " ".join(str(text or "").split())


def registered() -> List[Tuple[str, str, Path]]:
    """(name, version, manifest) of every registered package, by name and
    version."""
    reg = H.registry()
    found = []
    for manifest in reg.glob("*/*/manifest.yaml") if reg.is_dir() else []:
        found.append((manifest.parent.parent.name, manifest.parent.name, manifest))
    return sorted(found, key=lambda t: (t[0], _vtuple(t[1])))


def names() -> List[str]:
    """The known packages, then any other one this machine has registered."""
    return list(KNOWN) + sorted({n for n, _, _ in registered()} - set(KNOWN))


def manifest_data(path: Path) -> Dict:
    try:
        data = read_package_file(path) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def manifest_description(path: Path) -> str:
    """A package manifest's one-line description: a simulator's or the SDK's."""
    return _one_line(manifest_data(path).get("description"))


def native_root_of(path: Path) -> Optional[str]:
    """The native install root a registered manifest names, as written."""
    data = manifest_data(path)
    return ((data.get("runtime") or {}).get("native") or {}).get("root")


def description(name: str, version: Optional[str] = None) -> str:
    """What a package is: its registered manifest's description, else the
    line this core knows it by."""
    for n, v, path in reversed(registered()):
        if n == name and (version is None or v == version):
            text = manifest_description(path)
            if text:
                return text
    return KNOWN.get(name, "")


def origin(entry: Path) -> str:
    """How a registered package was installed, in the words doctor prints."""
    commit, source = entry / H.COMMIT_FILE, entry / H.SOURCE_FILE
    if commit.is_file():
        said = f"release v{entry.name}, commit {commit.read_text().strip()[:7]}"
        pulled = prebuilt_of(entry)
        return said + (f", prebuilt image {pulled}" if pulled else "")
    if source.is_file():
        return f"built from the checkout {source.read_text().strip()}, not a release"
    return "installed before 1.14"


def native_place(prefix: Path) -> str:
    """Where a native install sits, for doctor: the install home, the stated
    root, or ~/sim where releases before 1.14 put it."""
    m = _machine()
    p = Path(prefix)
    for root, what in ((m.hfim_home(), "in the install home"),
                       (m.native_root(), "in HFIM_NATIVE_ROOT"),
                       (m.legacy_native_root(), "beside the install home, where hfim "
                                                "before 1.14 put it")):
        try:
            if p.resolve().is_relative_to(Path(root).resolve()):
                return f"{what} ({p})"
        except OSError:
            continue
    return str(p)


def native_prefix(name: str, version: str, built: bool = False) -> Path:
    """Where the native form of name@version is installed. `built`: it is
    being registered without a build (--no-build), so it is wherever it was
    built: HFIM_NATIVE_ROOT, else the older place beside HFIM_HOME (a Server
    Image builds there), else the default."""
    m = _machine()
    new = m.native_root() / name / version
    if built and m.stated_native_root() is None and not new.is_dir():
        old = m.legacy_native_root() / name / version
        if old.is_dir():
            return old.resolve()
    return new.resolve()


def is_known(name: str) -> bool:
    return name in KNOWN or name.startswith(PREFIX)


def listing(online: bool = False) -> List[str]:
    """The known packages with what each one is (`hfim sim install` outside a
    campaign repository). With `online`, the known ones are the published
    index's when it answers."""
    known = _index.descriptions("simulator", online) if online else KNOWN
    every = list(known) + sorted({n for n, _, _ in registered()} - set(known))
    width = max(len(n) for n in every)
    return [f"  {n:<{width}}  {description(n) or known.get(n) or '(no description)'}"
            for n in every]


# -- building and registering ------------------------------------------------

def _register(name: str, version: str, text: str, origin: Dict[str, str]) -> None:
    """The manifest into $HFIM_HOME/simulators/<name>/<version>, replaced in
    one rename. Its origin goes beside it: the release commit, or the
    checkout it was built from."""
    entry = H.registry() / name / version
    entry.mkdir(parents=True, exist_ok=True)
    for key, marker in (("commit", H.COMMIT_FILE), ("source", H.SOURCE_FILE),
                        ("native", H.NATIVE_FILE), ("prebuilt", H.PREBUILT_FILE)):
        path = entry / marker
        if origin.get(key):
            path.write_text(origin[key] + "\n")
        elif path.exists():
            path.unlink()
    registered_ = entry / "manifest.yaml"
    # A package whose own build script already registered this text is not
    # announced a second time.
    if registered_.is_file() and registered_.read_text() == text:
        return
    tmp = entry / f".manifest.yaml.{os.getpid()}"
    tmp.write_text(text)
    os.replace(tmp, registered_)
    print(f"registered {name}@{version} at {entry}")


def build_and_register(name: str, source: Path, data: Dict, *, no_build: bool,
                       origin: Dict[str, str], prebuilt: bool = False) -> int:
    """Build the package at `source` in the Simulator Form this machine asks
    for (HFIM_RUNTIME), then register it. The package's own scripts see a
    staging HFIM_HOME, so whatever they register lands here only through
    the one rename at the end. `prebuilt`: in the docker form, download the
    image the manifest names under runtime.docker.prebuilt instead of
    building it, when there is one and it can be pulled."""
    version = str(data.get("version"))
    text = (Path(source) / "manifest.yaml").read_text()
    native = (_machine().simulator_form_override() or "").lower() == "native"
    native_install = ((data.get("runtime") or {}).get("native") or {}).get("install")
    if native and not native_install:
        print(f"{name}@{version} has no runtime.native.install, so HFIM_RUNTIME=native "
              f"cannot install it.")
        return 1
    what = _one_line(data.get("description"))
    # Said before the build starts, and flushed: the build writes straight to
    # the terminal, and a buffered line would land after all of its output.
    print(f"{name}@{version}: {what or '(the package says nothing about itself)'}", flush=True)
    with H.staging(f"build-{name}-") as stage:
        env = dict(os.environ, HFIM_HOME=str(stage))
        if native:
            prefix = native_prefix(name, version, built=no_build)
            if not no_build:
                print(f"installing {name}@{version} natively into {prefix} "
                      f"(this takes a while, and happens once)", flush=True)
                env[_env_name(name)] = str(prefix)
                script = Path(source) / str(native_install)
                try:
                    rc = subprocess.run([str(script)], cwd=str(source), env=env).returncode
                except (FileNotFoundError, PermissionError):
                    print(f"{script} is not executable.")
                    return 1
                if rc != 0:
                    print(f"native install failed ({rc}); nothing registered.")
                    return rc
                # What hfim built, `hfim uninstall` removes.
                origin = dict(origin, native=str(prefix))
            # The registered manifest describes the build: the prefix stands
            # where the package wrote its variable, so no export is needed.
            text = text.replace("${" + _env_name(name) + "}", str(prefix))
        else:
            build = Path(source) / "build.sh"
            pulled = _pull_prebuilt(name, version, data) if prebuilt and not no_build else None
            if pulled is not None and pulled.status == "refused":
                print(f"{name}@{version}: {pulled.reason}")
                print("nothing registered. `hfim sim install "
                      f"{name}@{version} --from-source` builds the image here instead.")
                return 1
            if pulled is not None and pulled.status == "pulled":
                origin = dict(origin, prebuilt=str(pulled.ref))
            elif not no_build and build.is_file():
                print(f"building {name}@{version} (this takes a while, and happens once)",
                      flush=True)
                try:
                    rc = subprocess.run([str(build)], cwd=str(source), env=env).returncode
                except (FileNotFoundError, PermissionError):
                    print(f"{build} is not executable.")
                    return 1
                if rc != 0:
                    print(f"build failed ({rc}); nothing registered.")
                    return rc
    _register(name, version, text, origin)
    return 0


def _pull_prebuilt(name: str, version: str, data: Dict):
    """The prebuilt image of a docker-form release, pulled and tagged
    (fim.install.prebuilt.fetch). A pull that fails says why in one line,
    and the build runs instead; None when the manifest names no image."""
    from fim.install import prebuilt as P
    outcome = P.fetch(name, version, data)
    if outcome is not None and outcome.status == P.FALLBACK:
        print(f"not using the prebuilt image: {outcome.reason}; building it instead",
              flush=True)
    return outcome


def release_tag(name: str, version: Optional[str] = None) -> Tuple[str, str]:
    """The release a package installs from by name: (version, commit) of
    its tag v<version>, the highest tag when no version is given. Raises
    InstallError, before anything is cloned, when the package cannot be
    reached, has no release tag, or has none for that version, so --dry-run
    never claims it would install a package that has no release."""
    url = package_url(name)
    try:
        tags = remote_tags(url)
    except InstallError as e:
        raise InstallError(f"{name}: {e}") from e
    if version is None:
        version = highest_in_range(tags, None)
        if version is None:
            raise InstallError(
                f"{name} has no release tag (v<version>) at {url} yet, so it cannot be "
                f"installed by name. `hfim sim install --path <checkout>` builds a checkout.")
    elif version not in tags:
        have = ", ".join("v" + v for v in by_version(tags)) or "none"
        raise InstallError(f"{name} has no release v{version} (its tags: {have}).")
    return version, tags[version]


def release_manifest(name: str, version: str) -> Dict:
    """The manifest of release v<version>, from a clone of its tag removed
    at once: what a Server's prerequisite check reads (the compilers the
    package declares) before anything is installed. Raises InstallError."""
    with H.staging(f"{name}-{version}-manifest-") as tmp:
        clone_tag(package_url(name), version, tmp / name)
        data = manifest_data(tmp / name / "manifest.yaml")
    if str(data.get("version")) != version or data.get("name") != name:
        raise InstallError(f"tag v{version} of {package_url(name)} does not hold the "
                           f"manifest of {name}@{version}.")
    return data


def install_release(name: str, version: Optional[str] = None, *, no_build: bool = False,
                    rebuild: bool = False, from_source: bool = False) -> int:
    """Build and register name@version from a clone of its tag (the highest
    tag when no version is given). The clone is in $HFIM_HOME/tmp, and is
    gone when this returns. A docker-form release with a prebuilt image is
    downloaded rather than built, unless `from_source`."""
    url = package_url(name)
    try:
        version, _ = release_tag(name, version)
    except InstallError as e:
        print(e)
        return 1
    entry = H.registry() / name / version
    if (entry / "manifest.yaml").is_file() and not rebuild:
        print(f"{name}@{version} is installed ({origin(entry)}). "
              f"`hfim sim update {name} --rebuild` builds it again.")
        return 0
    with H.staging(f"{name}-{version}-") as tmp:
        src = tmp / name
        print(f"fetching {name} v{version} from {url}", flush=True)
        try:
            commit = clone_tag(url, version, src)
        except InstallError as e:
            print(f"{name}: {e}")
            return 1
        data = manifest_data(src / "manifest.yaml")
        if str(data.get("version")) != version or data.get("name") != name:
            print(f"tag v{version} of {url} does not hold the manifest of {name}@{version}.")
            return 1
        return build_and_register(name, src, data, no_build=no_build,
                                  origin={"commit": commit}, prebuilt=not from_source)
