# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim uninstall`: what hfim put on this machine, and a way out.

The footprint of a Local Machine: $HFIM_HOME, the native prefixes the
registered manifests name, and the hfim-* Docker images (the simulators'
and the templates' Build Images). A dry run lists them; --yes removes them and names the last
step, `pipx uninstall hfim-cli`. Campaign repositories are never touched.
A Server is taken down by its own steps, not by this command.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from fim import DOCS_URL
from fim.core.simulator_manifest import prebuilt_of
from fim.install import home as H

SERVER_TEARDOWN = f"{DOCS_URL}/manual/uninstalling.md#on-a-server"


def _machine():
    from fim.core import machine_binding
    return machine_binding


def _images() -> Tuple[List[str], Optional[str]]:
    """The hfim-* images Docker holds (registered simulators' images and
    template Build Images alike), or why Docker could not be asked."""
    if shutil.which("docker") is None:
        return [], None
    r = subprocess.run(["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return [], (r.stderr or "docker images failed").strip().splitlines()[-1]
    names = [line.strip() for line in r.stdout.splitlines()]
    found = {n for n in names if n.startswith("hfim-") and not n.endswith(":<none>")}
    # A prebuilt image is also held under the registry reference it was
    # pulled by, which `docker images` lists without a tag.
    for manifest in H.registry().glob("*/*/manifest.yaml") if H.registry().is_dir() else []:
        ref = prebuilt_of(manifest.parent)
        if ref and subprocess.run(["docker", "image", "inspect", ref],
                                  capture_output=True).returncode == 0:
            found.add(ref)
    return sorted(found), None


def _native_prefixes() -> Tuple[List[Path], List[Path]]:
    """(remove, leave): the native install roots the registered manifests
    name. One hfim built (its registry entry records it), or a
    <root>/<name>/<version> under the native root or the place beside
    HFIM_HOME releases before 1.14 used, is an hfim install; any other root (a
    developer's own build, named with HFIM_SIM_<NAME>) is left alone."""
    from fim.core.simulator_manifest import _subst
    from fim.install.simulators import native_root_of, registered
    m = _machine()
    roots = {m.native_root().resolve(), m.legacy_native_root().resolve()}
    remove, leave = [], []
    for name, version, manifest in registered():
        stated = native_root_of(manifest)
        if not stated:
            continue
        root = Path(_subst(stated, ""))
        if "$" in str(root) or not root.is_dir():
            continue
        root = root.resolve()
        built = manifest.parent / H.NATIVE_FILE
        ours = root.name == version and root.parent.name == name and (
            root.parent.parent in roots
            or (built.is_file() and Path(built.read_text().strip()).resolve() == root))
        (remove if ours else leave).append(root)
    return sorted(set(remove)), sorted(set(leave))


def uninstall(yes: bool) -> int:
    from fim.provision.plan import server_plan_path
    plan = Path(server_plan_path())
    if plan.is_file():
        print(f"This is a Server ({plan} exists). hfim uninstall removes what a "
              f"Local Machine installed, and a Server is taken down with its own steps: "
              f"{SERVER_TEARDOWN}")
        return 1
    home = H.home().resolve() if H.home().exists() else H.home()
    here = Path.cwd().resolve()
    if home in (Path.home().resolve(), Path("/")) or here == home or home in here.parents:
        print(f"HFIM_HOME is {home}, which holds this directory or is your home directory; "
              f"hfim uninstall will not remove it. Point HFIM_HOME at hfim's own directory.")
        return 1

    prefixes, foreign = _native_prefixes()
    outside = [p for p in prefixes if home not in p.parents]
    images, docker_problem = _images()

    verb = "Removing" if yes else "hfim uninstall --yes would remove"
    print(f"{verb}:")
    nothing = True
    if H.home().exists():
        held = ", ".join(sorted(p.name for p in H.home().iterdir())) or "empty"
        print(f"  {home}   (holding {held})")
        nothing = False
    for p in outside:
        print(f"  {p}   (a native simulator build)")
        nothing = False
    for image in images:
        print(f"  docker image {image}")
        nothing = False
    if nothing:
        print("  nothing: hfim has installed nothing here")
    for p in foreign:
        print(f"Left alone: {p}, a native build a manifest names that hfim did not install "
              f"there; remove it yourself if you no longer need it.")
    if docker_problem:
        print(f"Docker could not list its images ({docker_problem}); start it and run this "
              f"again to remove the hfim-* images.")
    print("Campaign repositories are not touched: their campaigns, results and Goldens stay "
          "where they are.")
    if not yes:
        print("\nDry run: nothing was removed. `hfim uninstall --yes` removes the above; "
              "`pipx uninstall hfim-cli` then removes the hfim command.")
        return 0

    failed = False
    for image in images:
        r = subprocess.run(["docker", "image", "rm", image], capture_output=True, text=True)
        if r.returncode != 0:
            failed = True
            print(f"  could not remove {image}: {(r.stderr or r.stdout).strip()[-200:]}")
    for path in outside:
        shutil.rmtree(path, ignore_errors=True)
        for parent in (path.parent, path.parent.parent):    # sim/<name>, then sim
            try:
                parent.rmdir()          # only when it is left empty
            except OSError:
                break
    if H.home().exists():
        shutil.rmtree(H.home(), ignore_errors=True)
    for path in [H.home(), *outside]:
        if path.exists():
            failed = True
            print(f"  could not remove all of {path}")
    print("\nDone." if not failed else "\nSome of it is still there (above).")
    print("Last step, the hfim command itself:")
    print("  pipx uninstall hfim-cli")
    return 1 if failed else 0
