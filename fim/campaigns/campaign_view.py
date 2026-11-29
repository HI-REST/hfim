# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The campaign View.

What the campaign and its runner take from configuration once the other
Views (FaultPlan, QemuLaunch, InjectionClock, GoldenSpec, ClassifierSpec,
ResultsSpec, HookSpec, the Machine Binding) have taken theirs: the
campaign's identity (benchmark, seed, injections, fault model, targets,
name and label), how it runs (backend, workers, cores, cluster, ports,
the ELF and firmware it boots, checkpoint settings) and the gem5 campaign
loop's own settings (memory backend, McPAT, cache coordinates, the fault
mask). base_campaign and run_campaign read these fields and no key.

Each field holds the resolved value. Its default is the one the readers
used when a campaign was built from a bare dict (the tests do), so a field
with no Setting default keeps that behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class CampaignSpec:
    benchmark: Any
    seed: Any
    num_injections: Any
    num_workers: int
    fault_model: Any
    fault_target: Optional[str]
    target_types: Any
    campaign_name: Optional[str]
    description: Optional[str]
    campaign_label: str
    arch: Optional[str]
    xlen: Any
    simulator: Optional[str]
    # The template's pin, when the campaign states another.
    template_simulator: Optional[str]
    simulator_backend: Optional[str]
    # The probe package a hardware campaign runs through.
    probe: Optional[str]
    num_cores: int
    target_cluster: int
    elf_path: Optional[str]
    firmware_path: Optional[str]
    sd_image_path: Optional[str]
    board_spec: Optional[str]
    qemu_path: Optional[str]
    gdb_path: Optional[str]
    gdb_port: int
    qmp_port: int
    checkpoint_stated: bool
    checkpoint: Any                 # the checkpoint: block as stated
    checkpoint_dir: Optional[str]
    checkpoint_locations: Tuple[Any, ...]
    cache_set: Any
    cache_way: Any
    fault_mask: Any
    mem_backend: str
    nvmain_config: Optional[str]
    mcpat: bool
    mcpat_template: Optional[str]
    mcpat_binary: str
    mcpat_translator: str
    multi_bit_count: int
    memory_per_core: Any
    section: Any
    target_variable: Any
    detection_string: Optional[str]
    log_level: Optional[str]
    # The files the campaign includes, as the Resolver read them.
    included_files: Tuple[Mapping[str, Any], ...]

    @property
    def backend(self) -> str:
        return self.simulator_backend or "qemu"


def campaign_spec(config: Optional[Mapping[str, Any]]) -> CampaignSpec:
    config = config or {}
    g = config.get
    return CampaignSpec(
        benchmark=g("benchmark"),
        seed=g("seed"),
        num_injections=g("num_injections"),
        num_workers=int(g("num_workers", 1) or 1),
        fault_model=g("fault_model"),
        fault_target=g("fault_target"),
        target_types=g("target_types"),
        campaign_name=g("campaign_name"),
        description=g("description"),
        campaign_label=g("campaign_label", "") or "",
        arch=g("arch"),
        xlen=g("xlen"),
        simulator=g("simulator"),
        template_simulator=g("_template_simulator"),
        probe=g("probe"),
        simulator_backend=g("simulator_backend"),
        num_cores=int(g("num_cores", 1) or 1),
        target_cluster=int(g("target_cluster", 0) or 0),
        elf_path=g("elf_path"),
        firmware_path=g("firmware_path"),
        sd_image_path=g("sd_image_path"),
        board_spec=g("board_spec"),
        qemu_path=g("qemu_path"),
        gdb_path=g("gdb_path"),
        # 0 asks for a free port (a Run Fact the campaign allocates).
        gdb_port=int(g("gdb_port", 0) or 0),
        qmp_port=int(g("qmp_port", 0) or 0),
        checkpoint_stated=g("checkpoint") is not None,
        checkpoint=g("checkpoint"),
        checkpoint_dir=g("checkpoint_dir"),
        checkpoint_locations=tuple(g("checkpoint_locations") or ()),
        cache_set=g("cache_set"),
        cache_way=g("cache_way"),
        fault_mask=g("fault_mask"),
        mem_backend=g("mem_backend", "gem5_builtin") or "gem5_builtin",
        nvmain_config=g("nvmain_config"),
        mcpat=bool(g("mcpat", False)),
        mcpat_template=g("mcpat_template"),
        mcpat_binary=g("mcpat_binary", "mcpat") or "mcpat",
        mcpat_translator=g("mcpat_translator", "scripts/gem5_to_mcpat.py")
        or "scripts/gem5_to_mcpat.py",
        multi_bit_count=int(g("multi_bit_count", 1) or 1),
        memory_per_core=g("memory_per_core"),
        section=g("section"),
        target_variable=g("target_variable"),
        detection_string=g("detection_string"),
        log_level=g("log_level"),
        included_files=tuple(g("_included_files") or ()),
    )
