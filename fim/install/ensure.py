# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Install what a campaign repository's template pins and this machine
lacks, one line per package.

`hfim init` calls this after it copies a template, and `hfim run` before
it runs, so nobody has to remember `hfim setup` first. The build output of
each package goes to a log under $HFIM_HOME/logs, printed only when the
install fails. `hfim setup` stays the command that says what each pin is
and repairs what is missing, with the full output.

The installs themselves are the ones `hfim sim install`, `hfim sdk
install` and `hfim probe install` run (`install_one`).
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from fim.core.configuration.template_pins import template_pins
from fim.core.simulator_manifest import (
    SimulatorManifestError, core_in_range, find_manifest, find_sdk, parse_package_ref,
    sdk_range,
)

LOG_TAIL = 15


@dataclass
class Outcome:
    installed: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    refusal: Optional[str] = None

    @property
    def ok(self) -> bool:
        return not self.failed and self.refusal is None


def _short(name: str) -> str:
    for prefix in ("hfim-sim-", "hfim-probe-"):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def missing(pins) -> List[Tuple[str, str, Optional[str]]]:
    """(kind, what, version) of every pin that is not installed: a simulator
    and a probe by name and version, the SDK by its range."""
    todo: List[Tuple[str, str, Optional[str]]] = []
    if pins.simulator:
        name, version = parse_package_ref(pins.simulator)
        try:
            find_manifest(name, version)
        except SimulatorManifestError:
            todo.append(("simulator", name, version))
    if pins.sdk:
        rng = sdk_range(pins.sdk)
        if find_sdk(start=pins.root, within=rng) is None:
            todo.append(("sdk", rng, None))
    if pins.probe:
        name, version = parse_package_ref(pins.probe, "probe")
        try:
            find_manifest(name, version, kind="probe")
        except SimulatorManifestError:
            todo.append(("probe", name, version))
    return todo


def label(kind: str, what: str, version: Optional[str]) -> str:
    if kind == "sdk":
        return f"sdk {what}" if what else "sdk"
    return f"{kind} {_short(what)}" + (f"@{version}" if version else "")


def install_one(kind: str, what: str, version: Optional[str]) -> bool:
    """One package installed, as its own install command does it. Its
    output goes wherever stdout is."""
    if kind == "sdk":
        from fim.install.remote import InstallError
        from fim.install.sdk import install_release
        try:
            install_release(what)
        except InstallError as e:
            print(f"hfim-sdk: {e}")
            return False
        return True
    if kind == "probe":
        from fim.install import probes
        return probes.install_release(what, version) == 0
    from fim.install import simulators
    from fim.install.setup import _docker_problem
    problem = _docker_problem()
    if problem:
        print(f"{what}@{version} builds a Docker image, and {problem}. `hfim doctor` says "
              f"how to fix it.")
        return False
    return simulators.install_release(what, version) == 0


@contextlib.contextmanager
def _into(log: Path) -> Iterator[None]:
    """stdout and stderr, this process's and its children's, into `log`."""
    log.parent.mkdir(parents=True, exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    with open(log, "w") as f:
        saved = []
        try:
            for fd in (1, 2):
                try:
                    saved.append((fd, os.dup(fd)))
                    os.dup2(f.fileno(), fd)
                except OSError:
                    pass
            with contextlib.redirect_stdout(f), contextlib.redirect_stderr(f):
                yield
        finally:
            f.flush()
            for fd, copy in saved:
                os.dup2(copy, fd)
                os.close(copy)


def _log_path(kind: str, what: str, version: Optional[str]) -> Path:
    from fim.core import machine_binding
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{kind}-{_short(what) or 'any'}-{version or ''}")
    return machine_binding.hfim_home() / "logs" / f"install-{slug.strip('_-')}.log"


def ensure(start=None, out: Callable[..., None] = print) -> Outcome:
    """Install what the template above `start` pins and is missing here. A
    repository with no hfim.yaml, or one that cannot be read, installs
    nothing: the command that called this says what is wrong with it."""
    result = Outcome()
    pins = template_pins(start)
    if pins is None or pins.error:
        return result
    if pins.core:
        import fim
        if not core_in_range(pins.core, fim.__version__):
            from fim.install.template import core_refusal
            result.refusal = core_refusal(pins.root)
            return result
    try:
        todo = missing(pins)
    except SimulatorManifestError as e:
        result.failed.append(str(e))
        out(str(e))
        return result
    for kind, what, version in todo:
        name = label(kind, what, version)
        log = _log_path(kind, what, version)
        out(f"installing {name} ...", end="", flush=True)
        try:
            with _into(log):
                ok = install_one(kind, what, version)
        except Exception as exc:          # a failed install must not lose its reason
            with open(log, "a") as f:
                f.write(f"\n{type(exc).__name__}: {exc}\n")
            ok = False
        if ok:
            out(" done")
            result.installed.append(name)
            continue
        out(" failed")
        try:
            tail = log.read_text(errors="replace").strip().splitlines()[-LOG_TAIL:]
        except OSError:
            tail = []
        for line in tail:
            out(f"  {line}")
        out(f"  The whole output is in {log}. `hfim setup` tries again and says more.")
        result.failed.append(name)
    return result
