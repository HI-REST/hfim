# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The template a campaign repository came from, checked.

Two questions. Is this hfim inside the template's `core:` range? run,
golden, build, doctor and setup stop when it is not, naming the `hfim
update` that fixes it. And has the template moved since `hfim init` copied
it? doctor asks the template's repository (one `git ls-remote`, and a fetch
to count the commits when it has moved) and keeps the answer in the
repository's .hfim/local/; `hfim run` repeats it in one line from there
while it is less than a day old, without going to the network.
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

from fim.core.configuration.template_pins import template_pins
from fim.core.simulator_manifest import (
    SimulatorManifestError, _vtuple, core_in_range, highest_in_range,
)
from fim.install.home import read_state
from fim.install.remote import InstallError, core_releases, git, remote_head

RECORD = Path(".hfim") / "template.yaml"
CACHE = Path(".hfim") / "local" / "template-check.json"
NOTICE_SECONDS = 24 * 3600


def _core_version() -> str:
    import fim
    return fim.__version__


def core_fix(range_spec: str) -> str:
    """The sentence that ends a core refusal: the `hfim update` that installs
    the highest hfim release inside the range."""
    try:
        tags = core_releases(timeout=30)
    except InstallError as e:
        return (f"The hfim releases could not be listed ({e}); with the network back, "
                f"`hfim update` installs the latest one.")
    best = highest_in_range(tags, range_spec)
    if best:
        return f"Install it with `hfim update v{best}`."
    latest = max(tags, key=_vtuple) if tags else None
    return (f"No hfim release is inside {range_spec} yet"
            + (f" (the latest is v{latest})" if latest else "")
            + "; `hfim update main` installs the development version.")


def core_refusal(start=None) -> Optional[str]:
    """None when this hfim is inside the `core:` range of the template
    above `start`, else why not, ending in the command that fixes it."""
    pins = template_pins(start)
    if pins is None or not pins.core:
        return None
    try:
        if core_in_range(pins.core, _core_version()):
            return None
    except SimulatorManifestError as e:
        return f"{pins.path}: core: {pins.core!r} is not a version range ({e})."
    return (f"{pins.path} asks for hfim {pins.core}, and this is hfim "
            f"{_core_version()}. {core_fix(pins.core)}")


def template_record(root: Path) -> Dict:
    """.hfim/template.yaml: what `hfim init` copied, and from where."""
    return read_state(Path(root) / RECORD)


def _count(url: str, base: str, head: str) -> Optional[int]:
    """Commits from `base` to `head` on the template's default branch. A
    throwaway clone of its history, without file contents where the host
    allows; None when `base` is not in that history."""
    with tempfile.TemporaryDirectory(prefix="hfim-template-") as tmp:
        bare = Path(tmp) / "t.git"
        r = git("clone", "--quiet", "--bare", "--filter=blob:none", url, str(bare), timeout=120)
        if r.returncode != 0:
            raise InstallError(f"could not fetch {url}: {(r.stderr or '').strip()[-120:]}")
        r = git("rev-list", "--count", f"{base}..{head}", cwd=bare)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def check_template(root: Path) -> Optional[str]:
    """doctor's line about the template: up to date, moved by how many
    commits, or why it could not be asked. Caches the answer for `hfim run`.
    None when the repository records no template commit."""
    rec = template_record(root)
    url, commit = rec.get("url"), str(rec.get("commit") or "")
    if not url or not commit:
        return None
    name = rec.get("template") or url
    url = str(url)
    try:
        head = remote_head(url)
        behind = 0 if head == commit else _count(url, commit, head)
    except InstallError as e:
        return f"  could not ask {name} whether it moved: {e}"
    _write_cache(root, {"template": name, "url": url, "commit": commit, "head": head,
                        "behind": behind, "checked_at": time.time()})
    if behind == 0:
        return f"  up to date with {name} ({head[:7]})"
    return f"  {moved(name, behind, commit, head)}; `hfim template update --dry-run` shows it"


def moved(name: str, behind: Optional[int], commit: str, head: str) -> str:
    if behind is None:
        return (f"{name} has moved to {head[:7]}, and this copy's {commit[:7]} is not in "
                f"its history")
    return f"{name} has moved {behind} commit(s) since this copy ({commit[:7]} -> {head[:7]})"


def _write_cache(root: Path, data: Dict) -> None:
    path = Path(root) / CACHE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")
    except OSError:
        pass   # a read-only repository: doctor still said it


def run_notice(start=None, now: Optional[float] = None) -> Optional[str]:
    """The one-line notice `hfim run` prints when doctor found, less than a
    day ago, that the template moved. Reads one file; never the network."""
    pins = template_pins(start)
    if pins is None:
        return None
    try:
        data = json.loads((pins.root / CACHE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "behind" not in data or data["behind"] == 0:
        return None
    age = (now if now is not None else time.time()) - float(data.get("checked_at") or 0)
    if not 0 <= age < NOTICE_SECONDS:
        return None
    # A copy updated since then answers for itself at the next doctor.
    if str(template_record(pins.root).get("commit") or "") != data.get("commit"):
        return None
    return (f"note: {moved(str(data.get('template')), data.get('behind'), str(data.get('commit')), str(data.get('head')))}"
            f" (hfim doctor, {int(age // 3600)} h ago); `hfim template update --dry-run` shows it")
