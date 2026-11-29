# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The lifecycle View.

What the hooks, the campaign coprocess and the per-injection serial feeder
take from configuration, after the lifecycle rules
(fim.core.configuration.lifecycle_rules) have checked it and normalised
coprocess.injection into serial_feeder_cmd. LifecycleManager, the serial
feeder, the golden run and the campaign runner read these fields and no key.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional, Tuple

DEFAULT_HOOK_TIMEOUT = 60


@dataclass(frozen=True)
class HookSpec:
    hooks: Tuple[Tuple[str, Any], ...]
    hook_timeout: int
    coprocess_campaign: Optional[Mapping[str, Any]]
    feeder_cmd: Optional[str]
    elf_path: Optional[str]
    # hooks or coprocess stated at all (what fleet dispatch strips, loudly)
    stated: Tuple[str, ...]

    def hook(self, point: str) -> Any:
        return dict(self.hooks).get(point)

    def off(self) -> "HookSpec":
        """The same run with no hook and no campaign coprocess (fleet
        dispatch, parallel workers). The per-injection feeder stays: it is
        not part of the lifecycle v1 surface that is sequential-only."""
        return replace(self, hooks=(), coprocess_campaign=None, stated=())


def hook_spec(config: Mapping[str, Any]) -> HookSpec:
    g = config.get
    hooks = g("hooks") or {}
    camp = g("_coprocess_campaign")
    return HookSpec(
        hooks=tuple(hooks.items()) if isinstance(hooks, Mapping) else (),
        hook_timeout=int(g("hook_timeout", DEFAULT_HOOK_TIMEOUT)),
        coprocess_campaign=dict(camp) if camp else None,
        feeder_cmd=g("serial_feeder_cmd") or None,
        elf_path=g("elf_path"),
        stated=tuple(k for k in ("hooks", "coprocess") if g(k)),
    )
