# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Where hfim reads configuration, found by a static scan.

The guard that keeps every configuration read inside the Configuration
Resolver. What remains outside the Resolver and its Views is declared in
the Key Schema with its reason
(schema.READ_EXCEPTIONS), and the guard holds the code to exactly that.
A read is one of:

  key    a string-keyed read of the loaded campaign configuration
         (`config["k"]`, `config.get("k", default)`, `.pop`, `.setdefault`)
  write  a string-keyed write into it (`config["k"] = v`)
  copy   a mutable copy of it (`dict(config)`, `config.copy()`,
         `{**config, ...}`): a copy escapes any read-only view, so it
         counts like a write
  iter   a walk over every key of it (`config.items()`, `.keys()`,
         `.values()`): a reader of every Setting at once
  yaml   a `yaml.safe_load` / `yaml.load` outside the loader and resolver
  env    an environment read (`os.environ.get`, `os.getenv`,
         `os.environ[...]`, `os.environ.setdefault`)

A receiver counts as "the loaded configuration" when its source names
config, cfg, conf, lc.config, loaded or merged. Reads of other mappings
(manifests, servers files, report rows) are not configuration and are not
guarded. The scan is keyed by (file, kind, key), never by line, so an edit
that moves a read does not trip the guard; adding one does.

Run as a module to print what the scan finds:
    .venv/bin/python3 -m tests.configuration.inventory
"""

from __future__ import annotations

import ast
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, Iterable, Iterator, Tuple

REPO_ROOT = Path(__file__).resolve().parents[2]

# Where reading configuration is the job: the Resolver, the loader that
# wraps it, and the View builders, each the one place a
# Consumer's values are derived.
OWNERS = ("fim/core/configuration/", "fim/utils/config.py",
          "fim/core/gem5_launch.py", "fim/core/qemu_launch.py",
          "fim/campaigns/fault_plan.py", "fim/core/hardware_view.py",
          "fim/core/hook_view.py", "fim/core/clock_view.py",
          "fim/core/golden_view.py", "fim/core/classifier_view.py",
          "fim/core/results_view.py", "fim/core/machine_binding.py",
          "fim/campaigns/campaign_view.py", "fim/utils/board_view.py",
          "fim/core/ovp_view.py", "fim/core/rtl_view.py",
          "fim/campaigns/sampling_view.py")

CONFIG_RECEIVER = re.compile(r"config|cfg|\bconf\b|lc\.config|loaded|merged", re.I)
ENV_CALLS = {"os.environ.get", "os.getenv", "os.environ.setdefault", "_os.environ.get",
             "os.environ.pop"}
SKIP_DIRS = {"__pycache__"}

Row = Tuple[str, str, str]  # (file, kind, key)


def _src(node: ast.AST, _text: str = "") -> str:
    """The node as code. ast.unparse, not the source offsets: Python 3.12
    gave expressions inside f-strings real positions and 3.9 did not, so
    offsets made the scan differ between the Mac and the Server."""
    try:
        return " ".join(ast.unparse(node).split())
    except Exception:
        return ""


def _str(node: ast.AST):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def scan_source(rel: str, text: str) -> Iterator[Row]:
    """Every guarded configuration read in one module's source."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Attribute) \
                and node.value.attr in ("get", "__getitem__") \
                and CONFIG_RECEIVER.search(_src(node.value.value)):
            # `g = config.get`: every later g("key") is a read the key scan
            # cannot see, so the alias itself is counted.
            yield rel, "alias", _src(node.value)
            continue
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if k is None and CONFIG_RECEIVER.search(_src(v)):
                    yield rel, "copy", _src(v)
            continue
        if isinstance(node, ast.Call):
            func = node.func
            fsrc = _src(func, text)
            if fsrc in ENV_CALLS:
                key = _str(node.args[0]) if node.args else None
                yield rel, "env", key or (_src(node.args[0], text) if node.args else "?")
                continue
            if fsrc.endswith("safe_load") or fsrc in ("yaml.load", "_yaml.load"):
                yield rel, "yaml", ""
                continue
            if fsrc == "dict" and len(node.args) == 1 and not node.keywords:
                arg = _src(node.args[0], text)
                if CONFIG_RECEIVER.search(arg) and not arg.startswith(("{", "(")):
                    yield rel, "copy", arg
                continue
            if isinstance(func, ast.Attribute):
                recv = _src(func.value, text)
                if "environ" in recv:
                    continue
                if func.attr == "copy" and not node.args and CONFIG_RECEIVER.search(recv):
                    yield rel, "copy", recv
                    continue
                if func.attr in ("items", "keys", "values") and not node.args \
                        and CONFIG_RECEIVER.search(recv):
                    yield rel, "iter", recv
                    continue
                if func.attr in ("get", "pop", "setdefault") and node.args:
                    key = _str(node.args[0])
                    if key is not None and CONFIG_RECEIVER.search(recv):
                        yield rel, ("write" if func.attr in ("pop", "setdefault") else "key"), key
        elif isinstance(node, ast.Subscript):
            key = _str(node.slice)
            if key is None:
                continue
            recv = _src(node.value, text)
            if "environ" in recv:
                yield rel, "env", key
                continue
            if CONFIG_RECEIVER.search(recv):
                yield rel, ("write" if isinstance(node.ctx, (ast.Store, ast.Del)) else "key"), key


def scan(root: Path = REPO_ROOT) -> Counter:
    """(file, kind, key) -> count over fim/, the owners excluded."""
    counts: Counter = Counter()
    for path in sorted((root / "fim").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if SKIP_DIRS & set(path.parts) or rel.startswith(OWNERS):
            continue
        counts.update(scan_source(rel, path.read_text()))
    return counts


def declared() -> Counter:
    """The reads the Key Schema declares as staying (schema.READ_EXCEPTIONS)."""
    from fim.core.configuration.schema import READ_EXCEPTIONS
    return Counter({(e.path, e.kind, e.key): e.count for e in READ_EXCEPTIONS})


def compare(actual: Counter, allowed: Counter) -> Tuple[Dict[Row, int], Dict[Row, int]]:
    """(grown, shrunk): rows with more reads than allowed, and allowlist
    rows with fewer reads in the code than listed."""
    grown = {r: n - allowed.get(r, 0) for r, n in actual.items() if n > allowed.get(r, 0)}
    shrunk = {r: n - actual.get(r, 0) for r, n in allowed.items() if actual.get(r, 0) < n}
    return grown, shrunk


def totals(counts: Iterable[Tuple[Row, int]]) -> Counter:
    out: Counter = Counter()
    for (_, kind, _), n in counts:
        out[kind] += n
    return out


if __name__ == "__main__":
    for (rel, kind, key), n in sorted(scan().items()):
        print(f"{rel}\t{kind}\t{key}\t{n}")
