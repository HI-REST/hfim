# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The campaign Settings the board helpers combine with board.yaml.

fim.utils.board answers questions about the platform (clusters, harts, the
clock, the exit device) from the template's Board Description and these
five Settings: where the board.yaml is, whether the run boots firmware, and
the campaign's num_cores, target_core and target_cluster. The helpers take
either a configuration or this View; they read no key themselves.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class BoardSettings:
    board_spec: Optional[str]
    firmware_path: Optional[str]
    num_cores: int
    target_core: Any
    target_cluster: int


def board_settings(config) -> BoardSettings:
    if isinstance(config, BoardSettings):
        return config
    config: Mapping[str, Any] = config or {}
    g = config.get
    return BoardSettings(
        board_spec=g("board_spec"),
        firmware_path=g("firmware_path"),
        num_cores=int(g("num_cores", 1) or 1),
        target_core=g("target_core"),
        target_cluster=int(g("target_cluster", 0) or 0),
    )
