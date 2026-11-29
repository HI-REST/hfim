# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Golden retention: list the Goldens of a campaign repository and remove
them on request.

A Golden is immutable once published and no run removes one; disk use
grows with every Execution Setup tried. This module is the one place in
hfim that removes a published Golden, and
only `hfim golden prune` calls it. The ArtifactStore itself still offers
no removal.

Who uses a Golden:
- a current campaign: a campaign file under campaigns/ whose Golden key,
  computed now from what is on disk, is this one;
- a Campaign Result: a provenance.json under results/ whose
  `artifacts.golden_key` names it. The newest of them is the last use.

A campaign whose key cannot be computed here (its simulator is not
installed, its ELF is not built, its file does not load) is "unresolved".
Its benchmark's Goldens are then protected, because the Golden it will use
cannot be told apart from the others.

A Superseded Golden has a Record of an older record_version.
No campaign of this core uses it, a Golden is measured once more in its
place, and the results compared against it keep their Provenance, so
nothing protects it: the unused sweep offers it for removal.
"""
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

from .records import ABSENT, RECORD_FILE
from .store import LocalArtifactStore, read_record, superseded_record

# `hfim doctor` warns above this much in golden/. Measured Goldens are about
# 176 KB (zephyr_pi) to 3 MB (zephyr_pktqueue), a PolarFire Checkpoint
# about 5 MB, so 1 GiB is a few hundred Goldens: well past what one study
# needs, early enough to act on.
GOLDEN_WARN_BYTES = 1 << 30

LEGACY_FLAT = "legacy"

# (benchmark directory of the Golden root, key) for a resolved campaign.
Resolution = Tuple[Path, str]
Resolver = Callable[[Path], Resolution]


class Unresolved(Exception):
    """The Golden key of a campaign cannot be computed on this machine."""


@dataclass
class ResultUse:
    path: Path
    at: str
    label: str = ""


@dataclass
class GoldenEntry:
    benchmark: str
    name: str                 # the Record Key, a key-shaped directory, or LEGACY_FLAT
    path: Path                # the key directory, or golden/<benchmark>/ for LEGACY_FLAT
    legacy: bool
    size: int
    campaigns: List[str] = field(default_factory=list)
    results: List[ResultUse] = field(default_factory=list)
    published: Optional[str] = None
    unresolved_users: List[str] = field(default_factory=list)
    # The older record_version of a Superseded Golden, else None.
    superseded: Optional[int] = None

    @property
    def ref(self) -> str:
        return f"{self.benchmark}/{self.name}"

    @property
    def last_use(self) -> Optional[ResultUse]:
        return max(self.results, key=lambda r: r.at) if self.results else None

    def protected_by(self) -> List[str]:
        """Why prune keeps this Golden unless it is named with --force. A
        Superseded Golden has no reason: nothing can use it again."""
        if self.superseded is not None:
            return []
        reasons = [f"campaign {c} uses it" for c in self.campaigns]
        reasons += [f"result {r.label or r.path.name} was compared against it" for r in self.results]
        reasons += [f"campaign {c} cannot be resolved here and runs this benchmark"
                    for c in self.unresolved_users]
        return reasons


@dataclass
class Inventory:
    root: Path
    entries: List[GoldenEntry]
    unresolved: List[Tuple[str, Optional[str], str]]   # (campaign, benchmark, reason)
    golden_roots: List[Path]

    @property
    def total_size(self) -> int:
        return sum(e.size for e in self.entries)

    def find(self, name: str) -> List[GoldenEntry]:
        """Entries `name` refers to: `<benchmark>/<key>` or a bare key."""
        if "/" in name:
            return [e for e in self.entries if e.ref == name.strip("/")]
        return [e for e in self.entries if e.name == name and e.name != LEGACY_FLAT]


# -- sizes -----------------------------------------------------------------

def tree_size(path: Path, files_only: bool = False) -> int:
    """Bytes under path (symlinks not followed). With files_only, only the
    files directly in it plus its checkpoints/ directory: the flat layout."""
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    total = 0
    if not path.is_dir():
        return 0
    if files_only:
        for p in path.iterdir():
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        ck = path / "checkpoints"
        if ck.is_dir():
            total += tree_size(ck)
        return total
    for dirpath, _, files in os.walk(path):
        for f in files:
            p = Path(dirpath) / f
            if not p.is_symlink():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    return total


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


# -- campaigns ---------------------------------------------------------------

def campaign_files(root: Path) -> List[Path]:
    """The campaign files of a repository: YAML under campaigns/ that
    name a benchmark, include other files or hold a batch. The temporary
    files a running batch writes (.hfim-batch-*) are not campaigns of their
    own."""
    from fim.core.configuration.sources import read_yaml
    base = Path(root) / "campaigns"
    if not base.is_dir():
        return []
    out = []
    for p in sorted(list(base.rglob("*.yaml")) + list(base.rglob("*.yml"))):
        if p.name.startswith("."):
            continue
        try:
            data = read_yaml(str(p))
        except Exception:
            out.append(p)          # unreadable: it may still be a campaign
            continue
        if isinstance(data, dict) and any(k in data for k in ("benchmark", "campaigns", "include")):
            out.append(p)
    return out


def _raw(path: Path) -> dict:
    from fim.core.configuration.sources import read_yaml
    try:
        data = read_yaml(str(path))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def service_resolver(hasher=None) -> Resolver:
    """A resolver over the same service `hfim run` plans with, sharing one
    ContentHasher across campaigns: a Boot Image is read once, not once per
    campaign. The hash cache is read, never written (listing changes
    nothing)."""
    from .adapters import repository_root
    from .adapters.config import hash_cache_file
    from .hashing import ContentHasher
    shared = {"hasher": hasher}

    def resolve(campaign: Path) -> Resolution:
        if shared["hasher"] is None:
            shared["hasher"] = ContentHasher(hash_cache_file(repository_root(Path(campaign))))
        return _resolve(Path(campaign), shared["hasher"])
    return resolve


def _resolve(campaign: Path, hasher) -> Resolution:
    """The Golden a campaign would use now. Raises Unresolved when this
    machine cannot say."""
    from .adapters import service_for
    from .inputs import SimulatorRefused, ToolchainRefused
    from .staleness import PlanRequest
    try:
        svc = service_for(campaign, hasher=hasher)
        record = svc.record("golden", PlanRequest(Path(campaign)))
        lc = svc.loader.load(Path(campaign))
        directory = svc.store.golden_dir(lc.benchmark, record.key)
    except (SimulatorRefused, ToolchainRefused) as e:
        raise Unresolved(str(e)) from None
    except Exception as e:  # a file that does not load is not a campaign we can key
        raise Unresolved(f"{type(e).__name__}: {e}") from None
    if record.value_of("build_output", "program_elf") in (None, ABSENT):
        raise Unresolved("its ELF is not built")
    if any(f.category == "simulator" and f.value == "unresolved" for f in record.fingerprints):
        raise Unresolved("its simulator binary is not found")
    return directory.parent, record.key


def _expand(campaign: Path) -> Iterable[Tuple[str, Path, Optional[Callable[[], None]]]]:
    """(label, file, cleanup) for a campaign file, one per entry of a batch.
    A batch entry is written beside its batch, as `hfim run` does, so its
    relative paths resolve the same way."""
    raw = _raw(campaign)
    from fim.utils.config import expand_batch, is_batch_config
    if not is_batch_config(raw):
        yield campaign.name, campaign, None
        return
    import yaml
    for i, entry in enumerate(expand_batch(raw, str(campaign.resolve().parent)), 1):
        tmp = campaign.parent / f".hfim-batch-{campaign.stem}-list-{i}-{uuid.uuid4().hex[:6]}.yaml"
        tmp.write_text(yaml.safe_dump(entry, sort_keys=False))
        yield f"{campaign.name}[{i}]", tmp, (lambda t=tmp: t.unlink(missing_ok=True))


def _resolve_campaigns(root: Path, resolver: Resolver):
    from fim.utils.config import stated_benchmark, stated_output_dir
    uses: Dict[Tuple[str, str], List[str]] = {}
    unresolved: List[Tuple[str, Optional[str], str]] = []
    roots: Set[Path] = set()
    output_dirs: Set[Path] = set()
    from fim.core.configuration.includes import included_files
    shared = included_files(root)
    for campaign in campaign_files(root):
        raw = _raw(campaign)
        out = stated_output_dir(raw)
        if out:
            p = Path(str(out)).expanduser()
            output_dirs.add(p if p.is_absolute() else root / p)
        label_base = str(campaign.relative_to(root)) if campaign.is_relative_to(root) else str(campaign)
        try:
            entries = list(_expand(campaign))
        except Exception as e:
            unresolved.append((label_base, None, f"{type(e).__name__}: {e}"))
            continue
        for label, path, cleanup in entries:
            label = label_base if label == campaign.name else label_base + label[len(campaign.name):]
            try:
                bench_dir, key = resolver(path)
            except Unresolved as e:
                if cleanup is None and Path(path).resolve() in shared:
                    # A file other campaigns include need not
                    # run on its own; its keys reach the Records through
                    # theirs.
                    continue
                bench = stated_benchmark(_raw(path))
                unresolved.append((label, str(bench) if bench else None, str(e)))
                continue
            finally:
                if cleanup:
                    cleanup()
            bench_dir = Path(bench_dir).resolve()
            roots.add(bench_dir.parent)
            uses.setdefault((str(bench_dir), key), []).append(label)
    return uses, unresolved, roots, output_dirs


# -- results -----------------------------------------------------------------

def result_uses(result_dirs: Iterable[Path], root: Optional[Path] = None) -> Dict[str, List[ResultUse]]:
    """Golden key -> the Campaign Results whose Provenance names it.

    A Campaign Result is the outermost directory holding a provenance.json:
    results/<output>/<campaign id>/ in a template repository. The
    per-injection provenance files a fleet campaign writes inside it name
    the same Golden and count once, and a results/ tree reached twice (the
    default and a campaign's output_dir under it) counts once too."""
    found: Set[Path] = set()
    for base in result_dirs:
        base = Path(base)
        if not base.is_dir():
            continue
        for depth in ("*", "*/*", "*/*/*", "*/*/*/*"):
            found.update(p.resolve() for p in base.glob(f"{depth}/provenance.json"))
    by_key: Dict[str, Dict[Path, str]] = {}
    for prov in sorted(found):
        top = prov.parent
        for parent in prov.parent.parents:
            if (parent / "provenance.json") in found:
                top = parent
        try:
            data = json.loads(prov.read_text())
        except (OSError, ValueError):
            continue
        artifacts = data.get("artifacts") or {}
        key = artifacts.get("golden_key") if isinstance(artifacts, dict) else None
        if not key:
            continue
        execution = data.get("execution") or {}
        at = execution.get("completed_at") or execution.get("started_at") or _mtime(prov)
        seen = by_key.setdefault(str(key), {})
        if top not in seen or at > seen[top]:
            seen[top] = at
    out: Dict[str, List[ResultUse]] = {}
    for key, uses in by_key.items():
        out[key] = [ResultUse(d, at, _label(d, root)) for d, at in sorted(uses.items())]
    return out


def _label(d: Path, root: Optional[Path]) -> str:
    if root is not None:
        for base in (Path(root).resolve() / "results", Path(root).resolve()):
            try:
                return str(d.relative_to(base))
            except ValueError:
                pass
    return str(d)


def _mtime(p: Path) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- inventory ---------------------------------------------------------------

def inventory(root: Path, resolver: Optional[Resolver] = None) -> Inventory:
    """Every Golden of the repository at `root`, with its users."""
    root = Path(root).resolve()
    uses, unresolved, roots, output_dirs = _resolve_campaigns(root, resolver or service_resolver())
    roots.add((root / "golden").resolve())
    result_dirs = {root / "results", *output_dirs}
    from fim.core.results_view import DEFAULT_OUTPUT_DIR, results_dir_default
    env_results = results_dir_default()
    if env_results != DEFAULT_OUTPUT_DIR:
        p = Path(env_results).expanduser()
        result_dirs.add(p if p.is_absolute() else root / p)
    results = result_uses(sorted(result_dirs), root)
    unresolved_benchmarks: Dict[str, List[str]] = {}
    for label, bench, _ in unresolved:
        unresolved_benchmarks.setdefault(bench or "*", []).append(label)

    entries: List[GoldenEntry] = []
    for groot in sorted(roots):
        if not groot.is_dir():
            continue
        store = LocalArtifactStore(root, golden_root=groot)
        for bdir in sorted(p for p in groot.iterdir() if p.is_dir() and not p.name.startswith(".")):
            bench = bdir.name
            superseded = store.superseded_goldens(bench)
            for key, record in store.golden_records(bench).items():
                d = bdir / key
                entries.append(GoldenEntry(
                    bench, key, d, False, tree_size(d),
                    campaigns=list(uses.get((str(bdir.resolve()), key), [])),
                    results=list(results.get(key, [])),
                    published=(record.created_by or {}).get("at")))
            for key, raw in superseded.items():
                d = bdir / key
                entries.append(GoldenEntry(
                    bench, key, d, False, tree_size(d),
                    results=list(results.get(key, [])),
                    published=(raw.get("created_by") or {}).get("at"),
                    superseded=raw["record_version"]))
            for legacy in store.legacy_goldens(bench):
                if legacy.name in superseded and legacy.parent == bdir:
                    continue
                flat = legacy == bdir
                name = LEGACY_FLAT if flat else legacy.name
                entries.append(GoldenEntry(
                    bench, name, legacy, True, tree_size(legacy, files_only=flat),
                    results=list(results.get(name, [])) if not flat else []))
    for e in entries:
        # A Legacy or Superseded Golden is never reused, so a
        # campaign that cannot be keyed here cannot be using it either.
        if not e.legacy and e.superseded is None:
            e.unresolved_users = (unresolved_benchmarks.get(e.benchmark, [])
                                  + unresolved_benchmarks.get("*", []))
    return Inventory(root, entries, unresolved, sorted(r for r in roots if r.is_dir()))


# -- prune -------------------------------------------------------------------

@dataclass
class PrunePlan:
    remove: List[GoldenEntry]
    kept: List[Tuple[GoldenEntry, List[str]]]       # protected, with the reasons
    unknown: List[str]                                # names that match no Golden
    ambiguous: List[Tuple[str, List[GoldenEntry]]]

    @property
    def freed(self) -> int:
        return sum(e.size for e in self.remove)


def plan_prune(inv: Inventory, names: List[str], force: bool = False) -> PrunePlan:
    """What `hfim golden prune` removes.

    With names: those Goldens, each only if nothing uses it, or with
    --force. Without: every keyed Golden that no current campaign uses and
    no Campaign Result names, and every Superseded Golden. Legacy Goldens
    go only when named: they are listed, and the user decides.
    """
    plan = PrunePlan([], [], [], [])
    if names:
        seen: Set[str] = set()
        for name in names:
            found = inv.find(name)
            if not found:
                plan.unknown.append(name)
                continue
            if len(found) > 1:
                plan.ambiguous.append((name, found))
                continue
            entry = found[0]
            if entry.ref in seen:
                continue
            seen.add(entry.ref)
            reasons = entry.protected_by()
            if reasons and not force:
                plan.kept.append((entry, reasons))
            else:
                plan.remove.append(entry)
        return plan
    for entry in inv.entries:
        if entry.legacy:
            continue
        reasons = entry.protected_by()
        if reasons:
            plan.kept.append((entry, reasons))
        else:
            plan.remove.append(entry)
    return plan


def remove_golden(entry: GoldenEntry) -> None:
    """Remove one Golden on request. A key directory is first renamed out
    of the store, so a reader sees the whole Golden or none, the way it
    was published. The flat layout (LEGACY_FLAT) loses its files and its
    checkpoints/ directory; key directories beside them stay."""
    path = Path(entry.path)
    if entry.name == LEGACY_FLAT:
        for p in list(path.iterdir()):
            if p.is_file() or p.is_symlink():
                p.unlink()
        ck = path / "checkpoints"
        if ck.is_dir():
            _drop(ck)
        return
    if entry.superseded is not None:
        if superseded_record(path / RECORD_FILE) is None:
            raise FileNotFoundError(f"{path} is no longer a Superseded Golden")
    elif not entry.legacy and read_record(path / RECORD_FILE) is None:
        raise FileNotFoundError(f"{path} is no longer a published Golden")
    _drop(path)


def _drop(path: Path) -> None:
    gone = path.parent / f".prune-{path.name}-{uuid.uuid4().hex[:8]}"
    os.rename(path, gone)
    shutil.rmtree(gone)


# -- doctor ------------------------------------------------------------------

def golden_usage(root: Path) -> Optional[int]:
    """Bytes under <root>/golden, or None when there is no golden/."""
    g = Path(root) / "golden"
    return tree_size(g) if g.is_dir() else None


def size_warning(root: Path, threshold: Optional[int] = None) -> Optional[str]:
    """The `hfim doctor` line when golden/ is above the threshold."""
    used = golden_usage(root)
    limit = GOLDEN_WARN_BYTES if threshold is None else threshold
    if used is None or used <= limit:
        return None
    return (f"golden/ holds {human(used)}, above {human(limit)}. "
            f"`hfim golden list` shows each Golden and who uses it; "
            f"`hfim golden prune` removes the unused ones (a dry run until --yes).")


__all__ = ["GOLDEN_WARN_BYTES", "GoldenEntry", "Inventory", "LEGACY_FLAT", "PrunePlan",
           "ResultUse", "Unresolved", "campaign_files", "golden_usage", "human", "inventory",
           "plan_prune", "remove_golden", "result_uses", "service_resolver", "size_warning",
           "tree_size"]
