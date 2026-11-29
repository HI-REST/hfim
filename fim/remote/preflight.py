# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Preflight on the Local Machine: everything a Submission can be refused
for without asking a Server.

  1. Load each campaign with the hfim loader; a batch expands with
     expand_batch, exactly as a local batch does.
  2. Every path-valued setting is relative and resolves inside the
     repository, and every build_inputs path of hfim.yaml is
     in the Snapshot.
  3. The Campaign Requirements the Server checks in its own preflight.
  4. The Forwarded Environment: the Environment Inputs set here.
  5. One campaign id per campaign, by the local rule.

Nothing here opens a connection, and nothing computes a Preparation Plan:
those belong to the Server.
"""
import contextlib
import functools
import os
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

import yaml

from fim.core.artifacts.classification import PATH_SETTINGS
from fim.core.artifacts.inputs import ENVIRONMENT_INPUTS

from .snapshot import Snapshot, SnapshotBuilder, SnapshotError, git_env, is_generated

# Path-valued settings, beyond the classified ones: where results, Goldens
# and checkpoints go. On a Server they must stay inside the Run Tree too.
PATH_KEYS = frozenset(PATH_SETTINGS | {"output_dir", "golden_dir", "checkpoint_dir"})
WORKER_KEYS = ("num_workers",)


class PreflightError(Exception):
    """A refusal before any file moves. Holds one line per problem."""

    def __init__(self, problems: List[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


@dataclass
class PlannedCampaign:
    campaign_id: str
    config_path: str                     # relative to the repository root
    config_inline: Optional[Dict[str, Any]]
    benchmark: str
    output_dir: str                      # relative; the campaign lands in <output_dir>/<id>/
    simulator: Optional[str] = None
    runtime: Optional[str] = None
    simulator_backend: Optional[str] = None
    requires_qemu_patches: List[str] = field(default_factory=list)
    sets_workers: bool = False
    harts: int = 1                       # Harts per Injection, for the Concurrency Cap

    def requirement(self) -> Dict[str, Any]:
        return {"campaign_id": self.campaign_id, "config_path": self.config_path,
                "simulator": self.simulator, "runtime": self.runtime,
                "simulator_backend": self.simulator_backend,
                "requires_qemu_patches": list(self.requires_qemu_patches),
                "harts": self.harts}

    def body(self) -> Dict[str, Any]:
        return {"campaign_id": self.campaign_id, "config_path": self.config_path,
                "config_inline": self.config_inline}


@dataclass
class Preflight:
    root: Path
    campaigns: List[PlannedCampaign]
    snapshot: Snapshot
    requirements: Dict[str, Any]
    forwarded_env: Dict[str, str]
    notes: List[str] = field(default_factory=list)
    # The files the campaigns include, repository-relative. The
    # Snapshot carries them; a Server needs a core that reads `include:`.
    included: List[str] = field(default_factory=list)


# -- Core Identity ------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def core_identity() -> str:
    """The hfim release, and for a checkout that is not that release
    tag, also the content hash of its source tree."""
    from fim import __version__
    from fim.core.artifacts.hashing import hex_tree
    pkg = Path(__file__).resolve().parents[1]
    checkout = pkg.parent
    if not (checkout / ".git").exists():
        return __version__
    env = git_env()
    try:
        tags = subprocess.run(["git", "tag", "--points-at", "HEAD"], cwd=str(checkout),
                              capture_output=True, text=True, timeout=10, env=env).stdout.split()
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "fim"], cwd=str(checkout),
                               capture_output=True, text=True, timeout=30,
                               env=env).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        tags, dirty = [], "unknown"
    if f"v{__version__}" in tags and not dirty:
        return __version__
    return f"{__version__}+src.{hex_tree(pkg)[:16]}"


# -- Campaign files -----------------------------------------------------------

def _raw(path: Path) -> Any:
    """A configuration file as written, through the configuration
    package's reader: the path checks need the spellings before resolution
    makes them absolute."""
    from fim.core.configuration.sources import read_yaml
    try:
        return read_yaml(str(path))
    except (OSError, yaml.YAMLError) as e:
        raise PreflightError([f"{path}: cannot read it: {e}"]) from None


@contextlib.contextmanager
def expanded(campaign: Path) -> Iterator[List[Tuple[Path, Optional[Dict[str, Any]]]]]:
    """(file to load, batch entry or None) per campaign. A batch entry is
    written beside the batch file for as long as the block runs, as the
    local batch does, so its relative paths resolve the same way."""
    from fim.utils.config import ConfigValidationError, expand_batch, is_batch_config
    raw = _raw(campaign)
    if not is_batch_config(raw):
        yield [(Path(campaign), None)]
        return
    try:
        entries = expand_batch(raw)
    except ConfigValidationError as e:
        raise PreflightError([f"{campaign}: {e}"]) from None
    base, stem = Path(campaign).resolve().parent, Path(campaign).stem
    written: List[Path] = []
    try:
        from fim.utils.config import name_batch_entries
        name_batch_entries(entries, stem)
        out = []
        for i, entry in enumerate(entries, 1):
            p = base / f".hfim-remote-{stem}-{i}.yaml"
            p.write_text(yaml.safe_dump(entry, sort_keys=False))
            written.append(p)
            out.append((p, entry))
        yield out
    finally:
        for p in written:
            p.unlink(missing_ok=True)


def _inside(root: Path, value: Any) -> Optional[str]:
    """None when the path is relative and inside the repository, else why not."""
    text = str(value)
    if os.path.isabs(os.path.expanduser(text)):
        return "is absolute; on a Server it must name a file of the repository, relative to it"
    if not (root / text).resolve().is_relative_to(root):
        return "resolves outside the repository"
    return None


def path_problems(root: Path, label: str, config: Mapping[str, Any]) -> List[str]:
    problems = []
    for key in sorted(PATH_KEYS):
        value = config.get(key)
        if value in (None, ""):
            continue
        why = _inside(root, value)
        if why:
            problems.append(f"{label}: {key}: {value} {why}")
    return problems


def _board_patches(root: Path, loaded: Mapping[str, Any]) -> List[str]:
    from fim.utils.board import required_qemu_patches
    try:
        return required_qemu_patches(loaded)
    except Exception:
        return []


def _harts(loaded: Mapping[str, Any]) -> int:
    """`cpu.cores` of the board description."""
    from fim.utils.board import harts_per_injection
    try:
        return harts_per_injection(loaded)
    except Exception:
        return 1


def _worker_note(rest: List[str], raw: Mapping[str, Any]) -> bool:
    return any(k in raw for k in WORKER_KEYS) or "--workers" in rest


class PreflightService:
    def __init__(self, root: Path, *, builder: Optional[SnapshotBuilder] = None,
                 env: Optional[Mapping[str, str]] = None, now=None):
        self.root = Path(root).resolve()
        self.builder = builder or SnapshotBuilder(self.root)
        self.env = os.environ if env is None else env
        self._now = now or datetime.now

    def template(self) -> Dict[str, Any]:
        f = self.root / "hfim.yaml"
        data = _raw(f) if f.is_file() else {}
        return data if isinstance(data, dict) else {}

    def forwarded_env(self) -> Dict[str, str]:
        return {k: str(self.env[k]) for k in ENVIRONMENT_INPUTS if self.env.get(k)}

    def _ids(self, n: int, benchmarks: List[Tuple[str, Optional[str]]]) -> List[str]:
        from fim.utils.config import make_campaign_id
        t = self._now()
        ids: List[str] = []
        for bench, label in benchmarks:
            cid = make_campaign_id(bench, label, t)
            while cid in ids:
                t = t + timedelta(microseconds=1)
                cid = make_campaign_id(bench, label, t)
            ids.append(cid)
            t = t + timedelta(microseconds=1)
        return ids

    def run(self, campaign: Path, rest: Optional[List[str]] = None) -> Preflight:
        from fim.utils.config import ConfigError, load_config
        rest = list(rest or [])
        campaign = Path(campaign)
        problems: List[str] = []
        rel_campaign = self.builder.rel(campaign)
        if rel_campaign is None:
            raise PreflightError([f"{campaign}: the campaign file is outside the repository "
                                  f"{self.root}"])
        template = self.template()
        for key in ("board",):
            if template.get(key):
                why = _inside(self.root, template[key])
                if why:
                    problems.append(f"hfim.yaml: {key}: {template[key]} {why}")

        with expanded(campaign) as items:
            planned: List[PlannedCampaign] = []
            labels: List[Tuple[str, Optional[str]]] = []
            included: List[str] = []
            for i, (path, inline) in enumerate(items, 1):
                label = f"{rel_campaign}" + (f" entry {i}" if inline is not None else "")
                raw = inline if inline is not None else (_raw(path) or {})
                if not isinstance(raw, dict):
                    problems.append(f"{label}: not a campaign mapping")
                    continue
                problems.extend(path_problems(self.root, label, raw))
                try:
                    loaded = load_config(str(path))
                except ConfigError as e:
                    problems.append(f"{label}: {e}")
                    continue
                from fim.campaigns.campaign_view import campaign_spec
                from fim.core.machine_binding import package_request
                from fim.core.results_view import results_spec
                spec, package = campaign_spec(loaded), package_request(loaded)
                for f in spec.included_files:
                    if f.get("path") not in included:
                        included.append(str(f.get("path")))
                bench = str(spec.benchmark or "")
                labels.append((bench, spec.campaign_label or None))
                # The resolution made output_dir absolute under the repository
                # root; a Submission names it relative to the root, as the
                # Server's Run Tree lays it out.
                # The resolution made output_dir absolute under the root; the
                # Submission names it relative to the root.
                out_dir = str(results_spec(loaded).output_dir)
                try:
                    out_dir = str(Path(out_dir).resolve().relative_to(Path(self.root).resolve()))
                except ValueError:
                    pass
                planned.append(PlannedCampaign(
                    campaign_id="", config_path=rel_campaign, config_inline=inline,
                    benchmark=bench, output_dir=Path(out_dir).as_posix(),
                    simulator=package.simulator, runtime=package.runtime,
                    simulator_backend=spec.simulator_backend,
                    requires_qemu_patches=_board_patches(self.root, loaded),
                    sets_workers=_worker_note(rest, raw), harts=_harts(loaded)))
            if problems:
                raise PreflightError(problems)
            try:
                snapshot = self.builder.build([p for p, _ in items], extra=[campaign],
                                              skip=[p for p, inline in items if inline is not None])
            except SnapshotError as e:
                raise PreflightError([str(e)]) from None

        problems.extend(self._build_inputs(template, snapshot))
        if problems:
            raise PreflightError(problems)
        for pc, cid in zip(planned, self._ids(len(planned), labels)):
            pc.campaign_id = cid
        notes = []
        if any(pc.sets_workers for pc in planned):
            notes.append("note: --workers and num_workers do not apply on a Server; its Worker "
                         "Fleet and the Concurrency Cap set how many injections run at a time")
        requirements = {
            "core": template.get("core"),
            "simulator": template.get("simulator"),
            "campaigns": [pc.requirement() for pc in planned],
        }
        sdk = sdk_requirement(template)
        if sdk:
            requirements["sdk"] = sdk
        return Preflight(self.root, planned, snapshot, requirements, self.forwarded_env(), notes,
                         included)

    def _build_inputs(self, template: Mapping[str, Any], snapshot: Snapshot) -> List[str]:
        declared = template.get("build_inputs") or []
        if not isinstance(declared, list):
            return ["hfim.yaml: build_inputs: must be a list of repository paths"]
        sent = set(snapshot.manifest.paths())
        problems = []
        for item in declared:
            why = _inside(self.root, item)
            if why:
                problems.append(f"hfim.yaml: build_inputs: {item} {why}")
                continue
            p = (self.root / str(item)).resolve()
            if not p.exists():
                problems.append(f"hfim.yaml: build_inputs: {item} does not exist")
                continue
            files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
            for f in files:
                rel = f.relative_to(self.root).as_posix()
                if is_generated(rel) or any(part in ("__pycache__", ".git", ".hfim", "build")
                                            for part in Path(rel).parts):
                    continue
                if rel not in sent:
                    problems.append(f"hfim.yaml: build_inputs: {rel} is not in the Snapshot")
        return problems


def sdk_requirement(template: Mapping[str, Any]) -> Optional[str]:
    """The hfim-sdk pin a Server must satisfy: the template's
    `sdk:` when the SDK builds its benchmarks, that is when hfim.yaml
    declares no `build:` command of its own."""
    build = template.get("build")
    if isinstance(build, str) and build.strip():
        return None
    sdk = template.get("sdk")
    return str(sdk) if sdk else None
