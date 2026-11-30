# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The git side of installing: where a package lives, its release tags, and
a clone of one tag; and where hfim itself is installed from.

A release is a tag v<version> on the package's repository. Installing a
range takes the highest tag inside it, so the version a machine gets is
always one somebody released, never whatever a clone's HEAD happened to be.
hfim's own releases are on PyPI, unless HFIM_PACKAGE_ORG names a mirror,
whose hfim repository then has the tags.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional

from fim.core.simulator_manifest import _vtuple

_RELEASE = re.compile(r"^\d+(\.\d+)*$")


class InstallError(Exception):
    """An install that cannot go on. The message says why, and what to run."""


def _machine():
    from fim.core import machine_binding
    return machine_binding


def git_env() -> Dict[str, str]:
    """The environment hfim runs git in. A caller's GIT_DIR and friends (a
    pre-commit hook sets them) would point git at another repository, and a
    password prompt would hang a command waiting for nobody."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_DIR", "GIT_INDEX", "GIT_WORK_TREE",
                                "GIT_OBJECT", "GIT_COMMON"))}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(*args: str, cwd: Optional[Path] = None,
        timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """git with captured output. Raises InstallError when git cannot run."""
    try:
        return subprocess.run(["git", *args], cwd=str(cwd) if cwd else None,
                              env=git_env(), capture_output=True, text=True,
                              timeout=timeout)
    except FileNotFoundError:
        raise InstallError("git is not on PATH; install git, then run this again") from None
    except subprocess.TimeoutExpired:
        raise InstallError(f"git {args[0]} did not finish within {timeout:.0f} s "
                           f"(no network, or the host does not answer)") from None


def _reason(r: subprocess.CompletedProcess) -> str:
    lines = [l for l in (r.stderr or r.stdout or "").strip().splitlines() if l.strip()]
    return lines[-1].strip() if lines else f"git exited {r.returncode}"


def package_url(name: str) -> str:
    """The repository of a package: <HFIM_PACKAGE_ORG>/<name>.git."""
    return f"{_machine().package_org()}/{name}.git"


PYPI_PROJECT = "https://pypi.org/pypi/hfim-cli/json"


def core_repo_url() -> str:
    """The git repository of hfim in the package organisation."""
    return package_url("hfim")


def core_from_pypi() -> bool:
    """hfim's releases come from PyPI, unless HFIM_PACKAGE_ORG names a mirror."""
    return not _machine().package_org_stated()


def _pypi_releases(timeout: float) -> List[str]:
    """The release versions PyPI lists for hfim-cli, yanked ones left out."""
    try:
        with urllib.request.urlopen(PYPI_PROJECT, timeout=timeout) as r:  # noqa: S310 (fixed URL)
            data = json.load(r)
    except (OSError, ValueError) as e:
        raise InstallError(f"could not read {PYPI_PROJECT}: {e}") from None
    return [v for v, files in (data.get("releases") or {}).items()
            if _RELEASE.match(v) and files and not all(f.get("yanked") for f in files)]


def core_releases(timeout: float = 30) -> List[str]:
    """Every released version of hfim: PyPI's, or a mirror's v* tags."""
    if core_from_pypi():
        return _pypi_releases(timeout)
    return list(remote_tags(core_repo_url(), timeout=timeout))


def core_requirement(ref: str) -> str:
    """What pip installs for hfim at `ref`: `hfim-cli==<version>` from PyPI for a
    release (v1.15.5 or 1.15.5), else a git requirement for a branch or a
    tag of the repository (main, or any ref of a mirror)."""
    version = ref[1:] if ref.startswith("v") else ref
    if core_from_pypi() and _RELEASE.match(version):
        return f"hfim-cli=={version}"
    return core_pipx_spec(ref)


def core_pipx_spec(ref: str) -> str:
    """A pip VCS requirement for a tagged or development version of HFIM."""
    url = core_repo_url()
    if url.startswith("git@") and ":" in url:
        host, path = url.split(":", 1)
        url = f"ssh://{host}/{path}"
    elif "://" not in url:
        url = Path(url).resolve().as_uri()
    return f"git+{url}@{ref}"


def remote_tags(url: str, timeout: float = 60, any_version: bool = False) -> Dict[str, str]:
    """Each release tag of a repository: version -> commit. An annotated
    tag's commit is the peeled one, the commit a clone of the tag checks out.
    Only numeric versions count, unless `any_version`: a probe package's
    version is its vendor's (0.12.0-esp32-20260831), installed only by name."""
    r = git("ls-remote", "--tags", url, timeout=timeout)
    if r.returncode != 0:
        raise InstallError(f"could not reach {url}: {_reason(r)}")
    tags: Dict[str, str] = {}
    for line in r.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if not ref.startswith("refs/tags/v"):
            continue
        name = ref[len("refs/tags/"):]
        peeled = name.endswith("^{}")
        version = name.removesuffix("^{}")[1:]
        if (any_version or _RELEASE.match(version)) and (peeled or version not in tags):
            tags[version] = sha
    return tags


def by_version(versions) -> List[str]:
    return sorted(versions, key=_vtuple)


def remote_head(url: str, timeout: float = 30) -> str:
    """The commit of a repository's default branch (one `git ls-remote`)."""
    r = git("ls-remote", url, "HEAD", timeout=timeout)
    if r.returncode != 0 or not r.stdout.strip():
        raise InstallError(f"could not reach {url}: {_reason(r) if r.returncode else 'no HEAD'}")
    return r.stdout.split()[0]


def clone_tag(url: str, version: str, dest: Path, timeout: float = 600) -> str:
    """A clone of tag v<version> at `dest`. Returns the commit it checked out."""
    r = git("-c", "advice.detachedHead=false", "clone", "--quiet", "--depth", "1",
            "--branch", f"v{version}", url, str(dest), timeout=timeout)
    if r.returncode != 0:
        raise InstallError(f"could not clone v{version} of {url}: {_reason(r)}")
    return git("rev-parse", "HEAD", cwd=dest).stdout.strip()
