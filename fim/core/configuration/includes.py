# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Included Files: the one way two campaign files share settings.

A campaign file names other YAML files under `include:`, one path or a
list, each relative to the file that names it. The rules:

- The top wins. The file being run beats what it includes; an included
  file only fills the Settings still unset at that point: absent, or empty
  (None or ""). A Setting is
  filled whole, never merged into: two `observable_outputs` never mix.
- Depth first. An included file's own includes fill it before it fills the
  file above, so the file closer to the top wins.
- In one `include:` list the first file listed fills first, so it wins.
- Every included file lies inside <repository root>/campaigns/. A path that
  leaves it, a missing file (named with the file that includes it) and a
  cycle (named as the chain) are refused before anything runs.

`include` is a directive of the file, never a Setting: it is taken out of
each file before its keys are checked, and nothing downstream sees it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Tuple

import yaml

from . import schema as _schema
from . import sources as _sources
from .sources import SourceFile

INCLUDE_KEY = _schema.INCLUDE_KEY
CAMPAIGNS_DIR = "campaigns"

# The first hfim release that reads `include:`. A Server on an older
# core would refuse every campaign that includes a file (an unknown key), so
# the client refuses the Submission first, naming the Server's version.
INCLUDE_CORE = (1, 14, 0)


def reads_includes(core_identity: str) -> bool:
    """Whether an hfim of this Core Identity reads `include:`."""
    release = str(core_identity or "").split("+", 1)[0]
    parts = []
    for piece in release.split(".")[:3]:
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts + [0] * (3 - len(parts))) >= INCLUDE_CORE


def unset(value: Any) -> bool:
    """A Setting an included file may still fill: absent or empty, exactly
    as a benchmark's fim.yaml fills a campaign."""
    return value in (None, "")


def include_list(data: Mapping[str, Any], where: str) -> List[str]:
    """The paths a file names under `include:`, one or a list, in order."""
    from fim.utils.config import ConfigValidationError
    value = data.get(INCLUDE_KEY) if isinstance(data, Mapping) else None
    if value in (None, "", []):
        return []
    items = value if isinstance(value, list) else [value]
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ConfigValidationError(
                f"{where}: include: takes a file path or a list of file paths, "
                f"relative to {where}; got {item!r}")
    return [str(item).strip() for item in items]


def campaigns_dir(root: Path) -> Path:
    return (Path(root) / CAMPAIGNS_DIR).resolve()


def display(path: Path, root: Path) -> str:
    """A file as messages and Origins name it: relative to the repository
    root when it is inside it."""
    p = Path(path).resolve()
    try:
        return p.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(p)


def resolve_path(including: Path, item: str, root: Path) -> Path:
    """Where an `include:` entry points, refused when it leaves campaigns/.
    A relative path is relative to the file that names it; an absolute one
    (a batch entry's, resolved against its batch file) is taken as is."""
    from fim.utils.config import ConfigValidationError
    p = Path(item).expanduser()
    target = (p if p.is_absolute() else Path(including).resolve().parent / p).resolve()
    base = campaigns_dir(root)
    if not target.is_relative_to(base):
        raise ConfigValidationError(
            f"{display(including, root)} includes {item}, which is "
            f"{display(target, root)}, outside {display(base, root)}/: configuration lives "
            f"only under campaigns/, and so does every file a campaign includes. Move the "
            f"file into campaigns/ and include it from there.")
    return target


@dataclass(frozen=True)
class Filled:
    """One value an included file gave: the file that states it, and the
    chain of files from the top that led to it (the top first)."""
    value: Any
    path: str
    chain: Tuple[str, ...]


@dataclass
class Chain:
    """What the includes of one file gave: each filled key, and every file
    of the chain in the order it was read (the top file excluded)."""
    filled: Dict[str, Filled] = field(default_factory=dict)
    files: List[SourceFile] = field(default_factory=list)


def _read(path: Path, includer: Path, item: str, root: Path) -> SourceFile:
    from fim.utils.config import ConfigError, ConfigValidationError
    if not path.is_file():
        raise ConfigValidationError(
            f"{display(includer, root)} includes {item}, which does not exist "
            f"({display(path, root)})")
    try:
        source = _sources.read_hashed(str(path))
    except yaml.YAMLError as e:
        raise ConfigError(f"{display(path, root)} (included by {display(includer, root)}): "
                          f"failed to parse YAML: {e}")
    except OSError as e:
        raise ConfigError(f"{display(path, root)} (included by {display(includer, root)}): "
                          f"cannot read it: {e}")
    data = source.data if source.data is not None else {}
    if not isinstance(data, dict):
        raise ConfigValidationError(
            f"{display(path, root)} (included by {display(includer, root)}) is not a "
            f"mapping of settings")
    if "campaigns" in data:
        raise ConfigValidationError(
            f"{display(includer, root)} includes {display(path, root)}, a batch file "
            f"(campaigns:). A batch file runs; it cannot be included.")
    source.data = data
    return source


def _own_keys(source: SourceFile, root: Path,
              canonical: Callable[[Dict[str, Any], str], Dict[str, Any]]) -> Dict[str, Any]:
    data = {k: v for k, v in source.data.items() if k != INCLUDE_KEY}
    return canonical(data, display(Path(source.path), root))


def apply(top: Path, includes: List[str], config: Dict[str, Any], root: Path,
          canonical: Callable[[Dict[str, Any], str], Dict[str, Any]]) -> Chain:
    """Fill `config` (the top file's canonical keys) from the files `top`
    includes, depth first, the first listed first. `canonical(data, where)`
    maps a file's aliases and checks its keys, as the top file's were.
    Returns what was filled and the files read; refuses before filling
    anything when a file leaves campaigns/, is missing or closes a cycle."""
    from fim.utils.config import ConfigValidationError
    top = Path(top).resolve()
    out = Chain()

    def effective(path: Path, items: List[str], stack: Tuple[Path, ...]) -> Dict[str, Filled]:
        """The keys `path`'s includes give it, closest first."""
        values: Dict[str, Filled] = {}
        for item in items:
            target = resolve_path(path, item, root)
            if target in stack or target == path:
                cycle = " -> ".join(display(p, root) for p in (*stack, path, target))
                raise ConfigValidationError(f"include cycle: {cycle}")
            source = _read(target, path, item, root)
            out.files.append(source)
            chain = tuple(display(p, root) for p in (*stack, path))
            own = {k: Filled(v, display(target, root), chain)
                   for k, v in _own_keys(source, root, canonical).items()}
            below = effective(target, include_list(source.data, display(target, root)),
                              (*stack, path))
            for key, filled in below.items():
                if key not in own or unset(own[key].value):
                    own[key] = filled
            for key, filled in own.items():
                if key not in values or unset(values[key].value):
                    values[key] = filled
        return values

    given = effective(top, includes, ())
    for key, filled in given.items():
        # An empty value fills nothing: it says no more than its absence.
        if unset(config.get(key)) and not unset(filled.value):
            config[key] = filled.value
            out.filled[key] = filled
    return out


def record(files: List[SourceFile], filled: Mapping[str, Filled],
           root: Path) -> List[Dict[str, Any]]:
    """The Run Fact `_included_files`: every file of the chain once, in the
    order it was read, with its content hash and the keys it gave. The
    Provenance of a Campaign Result lists them."""
    seen: Dict[str, Dict[str, Any]] = {}
    for source in files:
        rel = display(Path(source.path), root)
        seen.setdefault(rel, {"path": rel, "sha256": source.digest, "keys": []})
    for key, f in sorted(filled.items()):
        if f.path in seen:
            seen[f.path]["keys"].append(key)
    return list(seen.values())


def included_files(root: Path) -> set:
    """Every file under campaigns/ that another file there includes, as
    written (no chain is checked here): the pieces campaigns share, which
    need not run on their own."""
    return {target for _, target in _include_edges(root)}


def includers_of(root: Path, path: Path) -> List[Path]:
    """The files under campaigns/ that name `path` under include:, as
    written: what to run instead when a shared piece is run on its own."""
    path = Path(path).resolve()
    return sorted({p for p, target in _include_edges(root) if target == path})


def _include_edges(root: Path):
    """(file, the file it includes) for every include: under campaigns/."""
    base = campaigns_dir(root)
    if not base.is_dir():
        return
    for p in sorted(list(base.rglob("*.yaml")) + list(base.rglob("*.yml"))):
        try:
            data = _sources.read_yaml(str(p))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        layers = [data, data.get("defaults") or {}] + [
            e for e in data.get("campaigns") or [] if isinstance(e, dict)]
        for layer in layers:
            items = layer.get(INCLUDE_KEY) if isinstance(layer, dict) else None
            for item in (items if isinstance(items, list) else [items]):
                if isinstance(item, str) and item.strip():
                    target = Path(item).expanduser()
                    yield p.resolve(), (target if target.is_absolute()
                                        else p.parent / target).resolve()
