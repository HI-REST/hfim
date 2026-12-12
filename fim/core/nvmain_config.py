# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The files an NVMain configuration reads besides itself.

NVMain reads a channel configuration for each CONFIG_CHANNEL<n> key and a
memory configuration for MM_CONFIG (DRAM caches, miss maps). A relative
name is taken from the directory of the file that names it (NVMain's
GetFilePath), an absolute one as given. Lines are `KEY value`; `;` starts
a comment.
"""

import re
from pathlib import Path
from typing import List

_INCLUDE_KEY = re.compile(r"^(CONFIG_CHANNEL\d+|MM_CONFIG)$")


def included_files(path: Path) -> List[Path]:
    """Every file `path` reads through its include keys, recursively, in
    the order first named. A named file that does not exist is listed too:
    NVMain fails on it, and the caller decides what a missing file means."""
    seen: List[Path] = []
    pending = [Path(path)]
    visited = set()
    while pending:
        current = pending.pop(0)
        if current in visited or not current.is_file():
            continue
        visited.add(current)
        for line in current.read_text(errors="replace").splitlines():
            fields = line.split(";", 1)[0].split()
            if len(fields) < 2 or not _INCLUDE_KEY.match(fields[0]):
                continue
            named = Path(fields[1])
            target = named if named.is_absolute() else current.parent / named
            if target not in seen:
                seen.append(target)
                pending.append(target)
    return seen
