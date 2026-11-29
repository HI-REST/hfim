# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim setup`: check what a campaign repository's template pins, and
repair it.

`hfim init` and `hfim run` install what is missing on their own, one line
per package (fim/install/ensure.py). Run inside a campaign repository, setup
reads `core:`, `simulator:`, `sdk:` and `probe:` from hfim.yaml, says what
each one is, installs what is missing into $HFIM_HOME with the full
output, and ends with `hfim doctor`'s report. It does not install
hfim itself: that is the program running, and replacing it mid-run is the
failure `hfim update` works around, so it names the `hfim update`.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Callable, List, Optional, Tuple

from fim.core.configuration.template_pins import template_pins
from fim.core.simulator_manifest import (
    SimulatorManifestError, _sdk_version, core_in_range, find_manifest, find_sdk,
    install_command, parse_package_ref, sdk_install_command, sdk_range,
)

SDK_DESCRIPTION = ("the build script and the fim_init/fim_exit calls a benchmark links "
                   "against")


def _machine():
    from fim.core import machine_binding
    return machine_binding


def _sdk_description(path) -> str:
    from fim.install.simulators import manifest_description
    if path is not None:
        text = manifest_description(path / "manifest.yaml")
        if text:
            return text
    return SDK_DESCRIPTION


def _docker_problem() -> Optional[str]:
    """Why a docker-form build cannot run here, or None."""
    if (_machine().simulator_form_override() or "").lower() == "native":
        return None
    if shutil.which("docker") is None:
        return "Docker is not installed"
    r = subprocess.run(["docker", "info"], capture_output=True, text=True)
    if r.returncode != 0:
        return ("this user cannot reach Docker" if "permission denied" in (r.stderr or "").lower()
                else "Docker is installed but its daemon is not running")
    return None


def _release_line(kind: str, what: str, version: Optional[str]) -> str:
    """What setup would install, by its release tag and commit, as `hfim
    sim install --dry-run` says it; or why it cannot, which the install
    would stop at before cloning anything."""
    from fim.install import simulators
    from fim.install.remote import InstallError
    from fim.install.sdk import release_in_range
    try:
        if kind == "simulator":
            version, commit = simulators.release_tag(what, version)
            return f"{what}@{version} from its release tag v{version} ({commit[:7]})"
        if kind == "probe":
            # A probe package is pinned by name and version; its
            # install finds the tag, as `hfim probe install` does.
            return f"{what}@{version}"
        version, commit = release_in_range(what)
        return (f"hfim-sdk@{version} from its release tag v{version} ({commit[:7]}), "
                f"the highest inside {what or 'any version'}")
    except InstallError as e:
        name = f"{what}@{version}" if kind in ("simulator", "probe") else f"hfim-sdk{what or ''}"
        return f"{name}: cannot be installed: {e}"


def setup(dry_run: bool, doctor: Callable[[], int], from_source: bool = False) -> int:
    import fim
    from fim.install import simulators
    from fim.install.template import core_refusal

    pins = template_pins()
    if pins is None:
        print("hfim setup installs what a campaign repository's template pins, and this "
              "is not one (no hfim.yaml here or in the directories above).")
        print("Start one from a template with `hfim init`: it copies the template and "
              "installs what it pins.")
        return 1
    if pins.error:
        print(f"{pins.path} cannot be read: {pins.error}")
        return 1
    print(f"{pins.root}: {pins.template or 'a campaign repository'}"
          + (f": {pins.description}" if pins.description else ""), flush=True)

    todo: List[Tuple[str, str, Optional[str]]] = []
    refusal = None
    if pins.core:
        if core_in_range(pins.core, fim.__version__):
            print(f"  hfim {pins.core}: this is {fim.__version__}")
        else:
            refusal = core_refusal(pins.root)
            print(f"  hfim {pins.core}: this is {fim.__version__}, outside it")
    if pins.simulator:
        name, version = parse_package_ref(pins.simulator)
        print(f"  simulator {pins.simulator}: {simulators.description(name, version)}")
        try:
            find_manifest(name, version)
            print("    installed")
        except SimulatorManifestError:
            print(f"    not installed: `{install_command(name, version)}`")
            todo.append(("simulator", name, version))
    if pins.sdk:
        rng = sdk_range(pins.sdk)
        found = find_sdk(start=pins.root, within=rng)
        print(f"  sdk {pins.sdk}: {_sdk_description(found)}")
        if found is not None:
            from fim.install.sdk import label
            print(f"    installed: hfim-sdk@{_sdk_version(found / 'manifest.yaml')} ({label(found)})")
        else:
            print(f"    not installed: `{sdk_install_command(pins.sdk)}`")
            todo.append(("sdk", rng, None))

    if pins.probe:
        from fim.install import probes
        name, version = parse_package_ref(pins.probe, "probe")
        print(f"  probe {pins.probe}: the GDB server in front of the template's board")
        try:
            find_manifest(name, version, kind="probe")
            print("    installed")
        except SimulatorManifestError:
            print(f"    not installed: `{probes.install_command(name, version)}`")
            todo.append(("probe", name, version))

    if refusal:
        print(f"\n{refusal}\nNothing was installed: run setup again after the update.")
        return 1
    if not todo:
        print("\nEverything the template pins is installed.")
    elif dry_run:
        print("\nWould install, into " + str(_machine().hfim_home()) + ":")
        for kind, what, version in todo:
            print(f"  {_release_line(kind, what, version)}")
        print("Dry run: nothing was installed. `hfim setup` installs them.")
    if dry_run:
        return 0

    failed = []
    for kind, what, version in todo:
        print(flush=True)
        if kind == "sdk":
            from fim.install.remote import InstallError
            from fim.install.sdk import install_release
            try:
                install_release(what)
            except InstallError as e:
                print(f"hfim-sdk: {e}")
                failed.append(sdk_install_command(pins.sdk))
            continue
        if kind == "probe":
            from fim.install import probes
            if probes.install_release(what, version) != 0:
                failed.append(probes.install_command(what, version))
            continue
        problem = _docker_problem()
        if problem:
            print(f"{what}@{version} builds a Docker image, and {problem}. `hfim doctor` below "
                  f"says how to fix it; then run `hfim setup` again.")
            failed.append(install_command(what, version))
            continue
        if simulators.install_release(what, version, from_source=from_source) != 0:
            failed.append(install_command(what, version))

    print("\nhfim doctor:", flush=True)
    rc = doctor()
    if failed:
        print("\nNot installed: " + "; ".join(f"`{c}`" for c in failed)
              + " (each says why above). Run `hfim setup` again once it is fixed.")
        return 1
    return rc
