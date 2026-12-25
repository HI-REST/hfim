# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a campaign repository's hfim.yaml pins for this machine.

The Template Manifest names the hfim range, the simulator package and
the hfim-sdk range the template's campaigns run with. `hfim setup`, `hfim
sim install` and `hfim sdk install` without a name, `hfim doctor`, `hfim
init` and the core check of run, golden and build read them here, from the
hfim.yaml found by the one rule a resolution uses (find_template_manifest).
None of these keys enters a Record: what they make this machine install
does, through the Toolchain and the Simulator Install.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from fim.core.configuration.sources import find_template_manifest, read_board, read_yaml


@dataclass(frozen=True)
class TemplatePins:
    path: Path                    # the hfim.yaml
    template: Optional[str] = None
    description: str = ""
    core: Optional[str] = None    # a range, ">=1.14,<2"
    simulator: Optional[str] = None   # an exact name@version
    sdk: Optional[str] = None     # as written: "hfim-sdk>=1.3,<2" or "hfim-sdk@1.0"
    probe: Optional[str] = None   # an exact name@version, for a physical board
    board: Optional[Path] = None  # the board.yaml it names, absolute
    toolchain: Mapping[str, Any] = field(default_factory=dict)   # its toolchain: block
    startup_arch: Optional[str] = None   # its startup: block's arch
    error: Optional[str] = None   # why hfim.yaml could not be read

    @property
    def root(self) -> Path:
        """The campaign repository."""
        return self.path.parent

    @property
    def arch(self) -> str:
        """The architecture the template's benchmarks are built for: its
        boot layer's, else its board's."""
        board = read_board(str(self.board)).get("board") if self.board else None
        return str(self.startup_arch
                   or (board.get("architecture") if isinstance(board, dict) else None)
                   or "riscv64")

    def board_hardware(self) -> Optional[Dict[str, Any]]:
        """The hardware: section of the template's board.yaml, None when
        the template names no board or the board is a simulated one."""
        return board_hardware(self.board) if self.board else None


def board_hardware(path: Path) -> Optional[Dict[str, Any]]:
    """The hardware: section of a board.yaml, None without one."""
    hardware = read_board(str(path)).get("hardware")
    return hardware if isinstance(hardware, dict) and hardware else None


def template_pins(start=None) -> Optional[TemplatePins]:
    """The pins of the hfim.yaml found from `start` (a campaign file or a
    directory; the working directory when None) upwards, or None outside a
    campaign repository."""
    start = Path(start or Path.cwd())
    anchor = start if start.is_file() else start / "hfim.yaml"
    found = find_template_manifest(str(anchor))
    if found is None:
        return None
    path = Path(found)
    try:
        data = read_yaml(str(path)) or {}
    except Exception as exc:  # unreadable YAML or a file that went away
        return TemplatePins(path, error=str(exc).splitlines()[0])
    if not isinstance(data, dict):
        return TemplatePins(path, error="hfim.yaml is not a mapping")

    def text(key: str) -> Optional[str]:
        value = data.get(key)
        return " ".join(str(value).split()) if value not in (None, "") else None

    startup = data.get("startup")
    return TemplatePins(path, template=text("template"),
                        description=text("description") or "", core=text("core"),
                        simulator=text("simulator"), sdk=text("sdk"), probe=text("probe"),
                        board=path.parent / str(data["board"]) if data.get("board") else None,
                        startup_arch=startup.get("arch") if isinstance(startup, dict) else None,
                        toolchain=data.get("toolchain") if isinstance(data.get("toolchain"), dict) else {})
