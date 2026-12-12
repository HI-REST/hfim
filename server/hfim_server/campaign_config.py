# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The campaign settings hfim-server acts on, from the hfim core's resolution.

The core resolves a campaign once: it refuses unknown keys and the
aliases it does not accept (`n_injections`, `injections`), and makes every path
Setting absolute against the repository root. A server that read the YAML
itself would accept a campaign the workers then refuse, and would put the
output tree where the workers do not write. So every campaign setting the
server acts on comes from core's `load_config`, never from the file.
"""

from __future__ import annotations

from typing import Any, Mapping


def resolve_campaign(config_path: str) -> Mapping[str, Any]:
    """The resolved campaign. Raises core's ConfigValidationError for a
    campaign core refuses and ConfigError for a file it cannot read."""
    from fim.utils.config import load_config  # noqa: PLC0415
    return load_config(str(config_path))


def injection_count(cfg: Mapping[str, Any]) -> int:
    return int(cfg.get("num_injections") or 0)


def output_root(cfg: Mapping[str, Any]) -> str:
    return str(cfg.get("output_dir") or "results")


def is_gem5(cfg: Mapping[str, Any]) -> bool:
    return str(cfg.get("simulator_backend") or "qemu").startswith("gem5")


def job_granularity(cfg: Mapping[str, Any]) -> str:
    """"injections" when core runs one injection of this campaign's backend
    per --inject-index, else "campaign" (one Job runs the whole campaign).

    A core whose JOB_GRANULARITY does not name "qemu" predates the table
    that names every backend (1.18.2 and earlier): it defaulted unnamed
    backends to "injections", while its run_single_index runs QEMU only.
    With such a core, only QEMU gets Injection Jobs."""
    import fim.core as core  # noqa: PLC0415
    if "qemu" not in getattr(core, "JOB_GRANULARITY", {}):
        from fim.campaigns.campaign_view import campaign_spec  # noqa: PLC0415
        backend = campaign_spec(dict(cfg)).backend
        return "injections" if backend == "qemu" else "campaign"
    return core.job_granularity(dict(cfg))


def is_sampled(cfg: Mapping[str, Any]) -> bool:
    """A campaign with `sampling:` stops on its own outcomes, so it runs as
    one job and is never fanned out per injection."""
    return cfg.get("sampling") is not None
