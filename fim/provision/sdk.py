# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hfim-sdk in the Machine Registry.

A template that compiles its benchmarks with hfim-sdk finds it through
`$HFIM_HOME/sdk/<version>` (find_sdk). On a Server that is the Machine
Registry, so `hfim server install` and `update` put the SDK there, the way
they put the simulators.

On a Local Machine `hfim sdk install` registers a link to the checkout. A
Server gets a copy of the files git tracks at the checkout's HEAD instead:
its builds must not change when someone pulls in an admin's home directory,
and a Member's account cannot read that directory anyway.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

import yaml

from fim.install.remote import package_url
from fim.provision import EXIT_PREREQUISITES, Refused
from fim.provision.plan import MACHINE_HOME

SDK_NAME = "hfim-sdk"
COMMIT_FILE = ".hfim-commit"


def sdk_dir(version: str) -> str:
    return f"{MACHINE_HOME}/sdk/{version}"


class SdkInstaller:
    """Copies the hfim-sdk checkout beside the hfim-server checkout into the
    Machine Registry. `cwd` is the directory that holds both."""

    def __init__(self, privilege, cwd: Path):
        self.privilege = privilege
        self.source = Path(cwd) / SDK_NAME

    def _git(self, *args: str) -> str:
        # The checkout belongs to the admin, and git refuses a tree another
        # user owns unless it is named safe.
        r = self.privilege.run(["git", "-c", f"safe.directory={self.source}",
                                "-C", str(self.source), *args])
        if r.returncode != 0:
            raise Refused(f"git {' '.join(args)} failed in {self.source}: "
                          f"{(r.stderr or r.stdout).strip()[-200:]}")
        return r.stdout.strip()

    def describe(self) -> Dict[str, str]:
        """What the checkout would install: {name, version, commit}."""
        manifest = self.source / "manifest.yaml"
        if not manifest.is_file() or not (self.source / "build.sh").is_file():
            raise Refused(f"no {SDK_NAME} checkout at {self.source}; a Server compiles "
                          f"benchmarks with it",
                          fix=f"git clone {package_url(SDK_NAME)} {self.source}",
                          code=EXIT_PREREQUISITES)
        try:
            # The one reader of package manifests (fim.core.simulator_manifest).
            from fim.core.simulator_manifest import read_package_file
            version = (read_package_file(manifest) or {}).get("version")
        except yaml.YAMLError as exc:
            raise Refused(f"{manifest} is not readable YAML: {exc}")
        if not version or Path(str(version)).name != str(version) or str(version) == "..":
            raise Refused(f"{manifest} declares no usable SDK release version")
        return {"name": SDK_NAME, "version": str(version), "commit": self._git("rev-parse", "HEAD")}

    def installed(self, entry: Dict[str, str]) -> bool:
        return registry_sdks(self.privilege).get(entry["version"]) == entry["commit"]

    def install(self, entry: Dict[str, str]) -> Dict[str, str]:
        dest = sdk_dir(entry["version"])
        tmp = f"{dest}.new"
        p = self.privilege
        script = ('set -e; rm -rf "$2"; mkdir -p "$2"; '
                  'git -c safe.directory="$1" -C "$1" archive --format=tar "$3" | tar -x -C "$2"; '
                  'printf "%s\\n" "$3" > "$2/' + COMMIT_FILE + '"; '
                  'if [ "$(id -u)" = 0 ]; then chown -R 0:0 "$2"; fi; chmod -R u+rwX,go+rX,go-w "$2"; '
                  'rm -rf "$4"; mv "$2" "$4"')
        r = p.run(["sh", "-c", script, "sh", str(self.source), str(p.path(tmp)),
                   entry["commit"], str(p.path(dest))])
        if r.returncode != 0:
            raise Refused(f"copying {SDK_NAME}@{entry['version']} into {dest} failed: "
                          f"{(r.stderr or r.stdout).strip()[-300:]}")
        return dict(entry)


def registry_sdks(privilege) -> Dict[str, Optional[str]]:
    """The SDK versions of the Machine Registry, each with its commit."""
    root = privilege.path(f"{MACHINE_HOME}/sdk")
    out: Dict[str, Optional[str]] = {}
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        if (d / "manifest.yaml").is_file() and (d / "build.sh").is_file():
            c = d / COMMIT_FILE
            out[d.name] = c.read_text().strip() if c.is_file() else None
    return out
