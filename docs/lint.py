#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""Check the pages for what makes them unreadable or wrong on GitHub.

Insider voice. "we", "our", "us" address a reader who already sits with
the team. The pages address the reader ("you") and describe the system
in the third person.

Time anchors. "currently", "no longer", "not yet" describe a moment
rather than the product, and they go stale silently
(https://developers.google.com/style/timeless-documentation).

Links. A relative link must reach a file, and a #fragment must reach a
heading of that file, using the anchors GitHub generates.

Shared blocks. A block between <!-- BEGIN shared/x.md --> and
<!-- END shared/x.md --> must equal shared/x.md. --fix rewrites them.

Generated pages. reference/configuration-keys.md is the output of
`hfim config keys --markdown` (HFIM's Key Schema). When an hfim that
knows the command is on PATH (or named by HFIM), the page must equal its
output; --fix rewrites it.

Run: python3 docs/lint.py [--fix]
"""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).parent

INSIDER = re.compile(r"\b(we|our|ours|us)\b", re.I)
TIME_ANCHOR = re.compile(
    r"\b(currently|for now|at the moment|no longer|used to|previously|"
    r"we decided|we chose|recently|soon|eventually|not yet|"
    r"has been renamed|instead of the old)\b", re.I)
EM_DASH = re.compile("\u2014")
MACRO = re.compile(r"\{\{.*?\}\}")
# A home directory or a bare host address is a recipe only its author can run.
PRIVATE_PATH = re.compile(r"/home/[a-z][a-z0-9_-]*/|\b(?!127\.0\.0\.1\b)\d{1,3}(?:\.\d{1,3}){3}\b")

FENCE = re.compile(r"^\s*```")
COMMENT = re.compile(r"<!--.*?-->")
LINK = re.compile(r"\]\((?!https?:|mailto:)([^)\s]*)\)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
SHARED = re.compile(r"(<!-- BEGIN (shared/[\w./-]+) -->\n)(.*?)(<!-- END \2 -->)", re.S)


def pages():
    return sorted(p for p in ROOT.rglob("*.md") if ".git" not in p.parts)


def prose_lines(text):
    """Lines outside fenced code, with inline code and comments removed."""
    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield n, COMMENT.sub("", re.sub(r"`[^`]*`", "", line))


def in_fence_at(text, pos):
    """True when pos lies inside fenced code, such as an example of a marker."""
    return sum(1 for line in text[:pos].splitlines() if FENCE.match(line)) % 2 == 1


def anchors(path):
    """The fragment GitHub gives each heading of a page."""
    seen, out = {}, set()
    in_fence = False
    for line in path.read_text().splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        m = HEADING.match(line)
        if in_fence or not m:
            continue
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(2))
        slug = re.sub(r"[^\w\- ]", "", text.replace("`", "").lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        out.add(slug if n == 0 else f"{slug}-{n}")
    return out


def check(path):
    text = path.read_text()
    out = []
    for n, line in prose_lines(text):
        for rx, label in ((INSIDER, "insider voice"), (TIME_ANCHOR, "time anchor"),
                          (EM_DASH, "em-dash"), (MACRO, "unrendered macro")):
            m = rx.search(line)
            if m:
                out.append((n, f"{label} ({m.group(0)!r})"))
    in_fence = False
    for n, line in enumerate(text.splitlines(), 1):
        m = PRIVATE_PATH.search(line)
        if m:
            out.append((n, f"private path ({m.group(0)!r})"))
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in LINK.finditer(COMMENT.sub("", line)):
            target, _, frag = m.group(1).partition("#")
            dest = (path.parent / target).resolve() if target else path
            if dest.is_dir() and (frag or (dest / "README.md").is_file()):
                dest = dest / "README.md"
            if not dest.exists():
                out.append((n, f"broken link -> {m.group(1)}"))
            elif frag and dest.is_file() and dest.suffix == ".md" and frag not in anchors(dest):
                out.append((n, f"broken anchor -> {m.group(1)}"))
    for m in SHARED.finditer(text):
        if in_fence_at(text, m.start()):
            continue
        src = ROOT / m.group(2)
        if not src.exists():
            out.append((text[:m.start()].count("\n") + 1, f"missing source {m.group(2)}"))
        elif m.group(3) != src.read_text():
            out.append((text[:m.start()].count("\n") + 1, f"stale copy of {m.group(2)} (run --fix)"))
    return out


def fix_shared(path):
    text = path.read_text()
    new = SHARED.sub(lambda m: m.group(1) + (ROOT / m.group(2)).read_text() + m.group(4)
                     if (ROOT / m.group(2)).exists() and not in_fence_at(text, m.start())
                     else m.group(0), text)
    if new != text:
        path.write_text(new)
        print(f"updated {path.relative_to(ROOT)}")


GENERATED = {"reference/configuration-keys.md": ["config", "keys", "--markdown"]}


def generated_pages(fix: bool):
    """(page, message) for each generated page that differs from its
    generator. Without an hfim that has the command, say so and check none."""
    import os
    import shutil
    import subprocess
    hfim = os.environ.get("HFIM") or shutil.which("hfim")
    for rel, args in GENERATED.items():
        if not hfim:
            print(f"{rel}: not compared (no hfim on PATH; set HFIM)")
            continue
        done = subprocess.run([hfim, *args], capture_output=True, text=True)
        if done.returncode != 0:
            print(f"{rel}: not compared ({hfim} has no `{' '.join(args[:2])}`)")
            continue
        page = ROOT / rel
        if page.read_text() == done.stdout:
            continue
        if fix:
            page.write_text(done.stdout)
            print(f"updated {rel}")
        else:
            yield rel, f"differs from `hfim {' '.join(args)}`; regenerate it (--fix), do not edit it"


def main() -> int:
    fix = "--fix" in sys.argv
    if fix:
        for page in pages():
            fix_shared(page)
    total = 0
    for rel, msg in generated_pages(fix):
        total += 1
        print(f"{rel}: {msg}")
    for page in pages():
        for n, msg in check(page):
            total += 1
            print(f"{page.relative_to(ROOT)}:{n}: {msg}")
    if total:
        print(f"\n{total} issue(s). Writing rules: CONTRIBUTING.md")
        return 1
    print("docs lint: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
