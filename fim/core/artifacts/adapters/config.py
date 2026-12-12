# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ConfigLoader and BuildOutputs over a campaign repository on disk.

The repository root is the directory holding hfim.yaml, found from the
campaign file upwards (the rule fim.utils.board uses for board.yaml).
Without an hfim.yaml it is the working directory, which is where `hfim run`
is started.
"""
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

import yaml

from ..inputs import LoadedCampaign


def repository_root(campaign: Path) -> Path:
    """The one rule (fim.core.configuration.sources.repository_root)."""
    from fim.core.configuration.sources import repository_root as _root
    return _root(str(campaign))


def resolve(lc: LoadedCampaign, value: Any) -> Path:
    """A path setting under the repository root. The Resolver already made
    path Settings absolute against it; a relative
    value here is one that did not come through it."""
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() else lc.root / p


class RepoConfigLoader:
    """fim.utils.config.load_config: defaults applied, included files
    merged, board_spec found. Internal keys (a leading underscore) are the
    loader's bookkeeping, not settings."""

    def load(self, campaign: Path) -> LoadedCampaign:
        from fim.utils.config import load_config
        campaign = Path(campaign)
        loaded = load_config(str(campaign))
        from fim.core.configuration.groups import build_record_settings
        config, included = build_record_settings(loaded)
        root = repository_root(campaign)
        from fim.campaigns.campaign_view import campaign_spec
        spec = campaign_spec(loaded)
        benchmark = str(spec.benchmark or "")
        # The template as the resolution read it: this loader does not open
        # hfim.yaml itself.
        template_path, template_data = getattr(loaded, "template", (None, {}))
        sources = [campaign.resolve()]
        sources += [p for p in dict.fromkeys(included) if p not in sources]
        if template_path:
            sources.append(Path(template_path).resolve())
        board = spec.board_spec
        if board and Path(str(board)).is_file():
            sources.append(Path(str(board)).resolve())
        return LoadedCampaign(
            path=campaign, root=root, benchmark=benchmark, config=config,
            template=dict(template_data), sources=tuple(sources))


def template_build(lc: LoadedCampaign) -> Optional[str]:
    """The build command hfim.yaml declares, or None for an SDK build."""
    build = lc.template.get("build")
    return build.strip() if isinstance(build, str) and build.strip() else None


def gem5_platform(lc: LoadedCampaign) -> str:
    """The gem5 full-system platform the campaign runs on, "" for syscall
    emulation (gem5_platform unset or `se`) and for any other backend."""
    if not lc.campaign.backend.startswith("gem5"):
        return ""
    from fim.core.gem5_launch import gem5_platform as platform_of
    return platform_of(lc.config)


def sdk_target(lc: LoadedCampaign) -> Optional[str]:
    """The hfim-sdk target that builds this campaign's program: qemu-bare,
    gem5-se for gem5 syscall emulation, or None for a gem5 full-system
    platform, which boots an image built for the board and has no SDK
    target."""
    if not lc.campaign.backend.startswith("gem5"):
        return "qemu-bare"
    return None if gem5_platform(lc) else "gem5-se"


def build_target_name(lc: LoadedCampaign) -> str:
    """The name of the Build's target in its Record: the SDK target, else
    gem5-<platform> for a board image."""
    return sdk_target(lc) or f"gem5-{gem5_platform(lc)}"


class RepoBuildOutputs:
    """Where the Build lands: the campaign's elf_path, firmware_path and
    sd_image_path, else the ELF hfim-sdk writes (the rule `hfim run` and
    the campaign share, fim.cli._benchmark_elf)."""

    def _elf(self, lc: LoadedCampaign) -> Optional[Path]:
        spec = lc.campaign
        if spec.elf_path:
            return resolve(lc, spec.elf_path)
        if sdk_target(lc) is None:
            # A board image is named, never found: the SDK's files in
            # benchmarks/<b>/build are builds for another target.
            return None
        import glob
        from fim.utils.config import pick_benchmark_elf
        b = lc.benchmark
        legacy = lc.root / "build" / b / "bin" / f"{b}.elf"
        if legacy.is_file():
            return legacy
        sdk_dir = lc.root / "benchmarks" / b / "build"
        hits = sorted(glob.glob(str(sdk_dir / f"{b}_*.elf"))) if sdk_dir.is_dir() else []
        picked = pick_benchmark_elf(b, hits, spec.arch, spec.simulator_backend)
        if picked:
            return Path(picked)
        arch = spec.arch or "riscv64"
        suffix = "_gem5" if sdk_target(lc) == "gem5-se" else ""
        return sdk_dir / f"{b}_{arch}{suffix}.elf"

    def build_dir(self, lc: LoadedCampaign) -> Path:
        if template_build(lc) is None:
            return lc.root / "benchmarks" / lc.benchmark / "build"
        elf = self._elf(lc)
        return elf.parent if elf is not None else lc.root / "build" / lc.benchmark

    def files(self, lc: LoadedCampaign) -> Mapping[str, Optional[Path]]:
        spec = lc.campaign
        return {
            "program_elf": self._elf(lc),
            "firmware": resolve(lc, spec.firmware_path) if spec.firmware_path else None,
            "boot_image": resolve(lc, spec.sd_image_path) if spec.sd_image_path else None,
        }


def hash_cache_file(root: Path) -> Path:
    """The ContentHasher cache of a repository: local state, never shared."""
    return root / ".hfim" / "hash-cache.json"
