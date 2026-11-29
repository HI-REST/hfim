# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hfim-sdk in the install home.

A release is a real directory, $HFIM_HOME/sdk/<version>: the files git
tracks at tag v<version> and .hfim-commit, the layout `hfim server install`
writes on a Server. A developer's checkout is registered as a link instead
(`hfim sdk install --path`), and `hfim doctor` says so.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fim.core.simulator_manifest import _sdk_version, _vtuple, highest_in_range, sdk_range
from fim.install import home as H
from fim.install.remote import InstallError, by_version, clone_tag, package_url, remote_tags

SDK = "hfim-sdk"


@dataclass(frozen=True)
class SdkEntry:
    """One entry of $HFIM_HOME/sdk."""
    path: Path                 # $HFIM_HOME/sdk/<name>
    version: Optional[str]     # what its manifest says; None for a dangling link
    commit: Optional[str]      # .hfim-commit of a release

    @property
    def linked(self) -> bool:
        return self.path.is_symlink()

    @property
    def target(self) -> Path:
        return Path(os.path.realpath(self.path))

    @property
    def working(self) -> bool:
        return (self.path / "manifest.yaml").is_file() and (self.path / "build.sh").is_file()


def entries() -> List[SdkEntry]:
    """The registry's SDKs, dangling links included, newest name first."""
    reg = H.sdk_dir()
    if not reg.is_dir():
        return []
    out = []
    for d in reg.iterdir():
        if d.name.startswith("."):
            continue
        if not (d.is_symlink() or d.is_dir()):
            continue
        version = _sdk_version(d / "manifest.yaml") if (d / "manifest.yaml").is_file() else None
        c = d / H.COMMIT_FILE
        commit = c.read_text().strip() if not d.is_symlink() and c.is_file() else None
        out.append(SdkEntry(d, version, commit))
    return sorted(out, key=lambda e: _vtuple(e.path.name), reverse=True)


def label(sdk: Path) -> str:
    """Where an SDK find_sdk returned came from, in the words doctor prints."""
    from fim.core.machine_binding import sdk_root
    if sdk_root() and Path(sdk_root()).expanduser().resolve() == Path(sdk).resolve():
        return "from HFIM_SDK"
    reg = H.sdk_dir()
    if Path(sdk).parent == reg:
        if Path(sdk).is_symlink():
            return f"linked checkout, not a release ({os.path.realpath(sdk)})"
        c = Path(sdk) / H.COMMIT_FILE
        if c.is_file():
            return f"release v{Path(sdk).name}, commit {c.read_text().strip()[:7]}"
        return "a copy without a release record"
    return "a checkout beside this directory (the layout before 1.3.0)"


def spec_range(spec: Optional[str]) -> str:
    """A version request typed on the command line or pinned by a template,
    as a range: `1.3.0` is that version, anything else reads like a pin
    (`hfim-sdk>=1.3,<2`, `>=1.3`, `hfim-sdk@1.0`)."""
    text = str(spec or "").strip()
    if re.fullmatch(r"v?\d+(\.\d+)*", text):
        return f"=={text.lstrip('v')}"
    return sdk_range(text)


def release_in_range(range_spec: str = "") -> Tuple[str, str]:
    """(version, commit) of the highest hfim-sdk release tag inside
    `range_spec`: what install_release installs, found before anything is
    cloned, so a dry run names it."""
    version, _, tags = _release(range_spec)
    return version, tags[version]


def _release(range_spec: str) -> Tuple[str, str, Dict[str, str]]:
    url = package_url(SDK)
    tags = remote_tags(url)
    if not tags:
        raise InstallError(f"{url} has no release tags (v<version>) yet")
    version = highest_in_range(tags, range_spec)
    if version is None:
        have = ", ".join("v" + v for v in by_version(tags))
        raise InstallError(f"no hfim-sdk release is inside {range_spec} ({url} has {have})")
    return version, url, tags


def install_release(range_spec: str = "") -> Path:
    """The highest hfim-sdk release inside `range_spec`, installed into
    $HFIM_HOME/sdk/<version>. Older versions stay: a template may pin them."""
    version, url, tags = _release(range_spec)
    return install_version(version, url, tags)


def install_version(version: str, url: Optional[str] = None, tags=None,
                    replace_link: Optional[Path] = None) -> Path:
    """hfim-sdk v<version> into $HFIM_HOME/sdk/<version>. A link already
    there is a linked checkout and stays, unless the migration asks to
    replace it (`replace_link`): it is then swapped for the release in one
    rename, so a working SDK stands there at every moment."""
    url = url or package_url(SDK)
    entry = H.sdk_dir() / version
    if entry.is_symlink() and entry != replace_link:
        raise InstallError(
            f"{entry} is a linked checkout of {os.path.realpath(entry)}, and stays one. To "
            f"use the release instead, remove the link and install again: "
            f"`rm {entry} && hfim sdk install {version}`")
    tags = tags if tags is not None else remote_tags(url)
    if version not in tags:
        raise InstallError(f"{url} has no tag v{version}")
    recorded = entry / H.COMMIT_FILE
    if recorded.is_file() and recorded.read_text().strip() == tags[version]:
        print(f"hfim-sdk@{version} is installed ({entry})")
        return entry
    H.sweep_replaced(H.sdk_dir())
    with H.staging(f"sdk-{version}-") as tmp:
        src = tmp / SDK
        print(f"fetching hfim-sdk v{version} from {url}", flush=True)
        commit = clone_tag(url, version, src)
        shutil.rmtree(src / ".git")
        have = _sdk_version(src / "manifest.yaml")
        if have != version or not (src / "build.sh").is_file():
            raise InstallError(f"tag v{version} of {url} is not an hfim-sdk {version} "
                               f"(its manifest says {have or 'nothing'})")
        (src / H.COMMIT_FILE).write_text(commit + "\n")
        H.place(src, entry)
    print(f"installed hfim-sdk@{version} ({commit[:7]}) in {entry}")
    return entry


def link_checkout(source: Path) -> Path:
    """Register a checkout as $HFIM_HOME/sdk/<its version>, a link: for
    people who develop the SDK. A pull in the checkout reaches every build."""
    source = Path(source).expanduser().resolve()
    if not (source / "manifest.yaml").is_file() or not (source / "build.sh").is_file():
        raise InstallError(f"{source} does not look like an hfim-sdk checkout "
                           f"(no manifest.yaml and build.sh)")
    version = _sdk_version(source / "manifest.yaml")
    if not version:
        raise InstallError(f"{source / 'manifest.yaml'} declares no version")
    entry = H.sdk_dir() / version
    if entry.exists() and not entry.is_symlink():
        raise InstallError(
            f"{entry} holds the hfim-sdk@{version} release; a linked checkout of the same "
            f"version would hide it. Remove the release first, then link again: "
            f"`rm -rf {entry} && hfim sdk install --path {source}`")
    entry.parent.mkdir(parents=True, exist_ok=True)
    link = entry.with_name(f".{version}.link-{os.getpid()}")
    if link.is_symlink():
        link.unlink()
    link.symlink_to(source, target_is_directory=True)
    os.replace(link, entry)
    print(f"registered hfim-sdk@{version} -> {source} (a linked checkout, not a release)")
    return entry
