# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Static guards: no domain code knows an adapter, and no hfim code goes
through the Old Entry Point. Both read the source with the ast module, so
comments and docstrings do not count."""
import ast
from pathlib import Path
from typing import Dict, List, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
FIM = ROOT / "fim"
ACCESS = FIM / "remote" / "access"
HERE = Path(__file__).parent


def _allow(name: str) -> List[Tuple[str, str]]:
    out = []
    for line in (HERE / name).read_text().splitlines():
        line = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
        if not line.strip():
            continue
        path, _, text = line.partition(":")
        out.append((path.strip(), text.strip()))
    return out


def _sources() -> Dict[Path, Tuple[ast.AST, List[str]]]:
    out = {}
    for py in sorted(FIM.rglob("*.py")):
        text = py.read_text()
        out[py] = (ast.parse(text), text.splitlines())
    return out


def _docstrings(tree: ast.AST) -> Set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def _module_of(py: Path) -> str:
    return ".".join(py.relative_to(ROOT).with_suffix("").parts)


def _imported(py: Path, node: ast.AST) -> List[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if node.level:
            pkg = _module_of(py).split(".")
            if py.name != "__init__.py":
                pkg = pkg[:-1]
            pkg = pkg[:len(pkg) - (node.level - 1)]
            base = ".".join(pkg + ([base] if base else []))
        return [base] + [f"{base}.{a.name}" for a in node.names]
    return []


def test_no_kind_outside_access():
    """Outside fim/remote/access/: no import of an adapter module, no read
    of a `kind` attribute (beyond the allow-listed unrelated ones), and no
    comparison against, or literal of, an adapter kind name."""
    from fim.remote import access
    kinds = set(access.TRANSPORTS) | set(access.CREDENTIALS)
    distinctive = kinds - {"none", "token", "command"}   # also ordinary words
    allow = _allow("kind_allowlist.txt")
    bad = []
    for py, (tree, lines) in _sources().items():
        if ACCESS in py.parents:
            continue
        rel = py.relative_to(ROOT).as_posix()
        docs = _docstrings(tree)
        for node in ast.walk(tree):
            for mod in _imported(py, node):
                if mod.startswith(("fim.remote.access.transports", "fim.remote.access.credentials")):
                    bad.append(f"{rel}:{node.lineno}: imports {mod}")
            if isinstance(node, ast.Attribute) and node.attr == "kind":
                text = lines[node.lineno - 1]
                if not any(p == rel and t in text for p, t in allow):
                    bad.append(f"{rel}:{node.lineno}: reads .kind: {text.strip()}")
            if isinstance(node, ast.Compare):
                for side in [node.left, *node.comparators]:
                    if isinstance(side, ast.Constant) and side.value in kinds \
                            and rel.startswith(("fim/remote/", "fim/cli.py")):
                        bad.append(f"{rel}:{node.lineno}: compares with kind {side.value!r}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and id(node) not in docs and node.value in distinctive:
                bad.append(f"{rel}:{node.lineno}: names the kind {node.value!r}")
    assert bad == []
    # The allow-list holds no stale entry.
    for path, text in allow:
        assert text in (ROOT / path).read_text(), (path, text)
