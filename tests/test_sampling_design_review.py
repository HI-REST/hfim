# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Review witnesses for the sampling design: each builds real campaigns from
a YAML file, draws with the production faultlist generator, and checks the
population the report gives against the faults that generator can draw.

Pinned cache sets stay separate zones, a pinned hart or memory slice is the
only part counted, the .stack-live alias of memory_start is unsized in
breakpoint mode, breakpoint retries (which can repeat a fault) get no finite
population correction, and one fixed PC has one window identity however it
is named.
"""

import json
from pathlib import Path
from types import SimpleNamespace
import pytest
import yaml

from fim.analysis.sampling_report import campaign_identity, campaign_population, combine
from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError
from fim.campaigns.cache_campaign import CacheCampaign
from fim.campaigns.memory_campaign import MemoryCampaign
from fim.campaigns.register_campaign import RegisterCampaign
from fim.campaigns.faultlist_builder import fault_identity
from fim.campaigns.injection_point_selector import InjectionPointSelector
from fim.campaigns.sampling_view import check_sampling
from fim.utils.prng import SeededPRNG

BASE = {
    "benchmark": "fixture",
    "seed": 34,
    "timeout": 15,
    "num_injections": 16,
    "sampling": {"margin": 0.05, "min_injections": 2},
    "fault_model": "single_bit_flip",
}
REG = {
    "fault_target": "register",
    "target_registers": ["x10"],
    "bit_width": 8,
    "simulator_backend": "qemu",
    "injection_mode": "breakpoint",
}
MEM = {"fault_target": "memory", "memory_access_size": 1}
CACHE = {
    "simulator_backend": "gem5",
    "injection_mode": "timer",
    "cache_lines": "all",
    "fault_target": "cache_l1d",
    "cache_config": {"l1d_size": "1kB", "l1d_assoc": 2, "line_size": 64},
}


class Elf:
    def get_symbol_address(self, name):
        return {"fim_init": 0x100, "fim_exit": 0x110, "kernel": 0x104}[name]


def campaign(root, name, cls, **settings):
    cfg = {**BASE, **settings}
    path = root / (name + ".yaml")
    path.write_text(yaml.safe_dump(cfg))
    c = cls(str(path))
    c.prng = SeededPRNG(cfg["seed"])
    c.elf_parser = Elf()
    c.window_hits = {0x100: 1, 0x104: 1}
    c.fim_init_icount, c.total_instructions = 100, 199
    return c


def report(c):
    return campaign_population(c, c.config)


def store(root, name, c, n, x):
    pop = report(c)
    ident = campaign_identity(
        {
            "benchmark": {"elf_sha256": "test-ELF"},
            "golden_run": {"trace_json": "test-golden"},
        },
        c.config["fault_model"],
        c.config["simulator_backend"],
        1,
        pop["instants"],
    )
    d = root / name
    d.mkdir()
    (d / "sampling.json").write_text(
        json.dumps(
            {
                "valid": n,
                "counts": {"sdc": x, "masked": n - x},
                "identity": ident,
                "population": pop,
            }
        )
    )
    (d / "metadata.json").write_text(
        json.dumps({"fault_model": c.config["fault_model"]})
    )
    return str(d)


def cache_sets(root, first_n=10, second_n=10):
    c0 = campaign(root, "set0", CacheCampaign, **CACHE, cache_set=0, cache_way=0)
    c1 = campaign(root, "set1", CacheCampaign, **CACHE, cache_set=1, cache_way=0)
    other = campaign(
        root,
        "memory",
        MemoryCampaign,
        **MEM,
        simulator_backend="gem5",
        injection_mode="timer",
        memory_start=0x200,
        memory_end=0x240,
    )
    other._memory_start, other._memory_end = 0x200, 0x240
    assert {
        c._select_cache_cell("l1d", lambda lo, hi: lo)["cache_set"] for c in (c0, c1)
    } == {0, 1}
    assert [
        next(iter(report(c)["zones"].values()))["space"] for c in (c0, c1, other)
    ] == [512] * 3
    return [
        store(root, "set0-run", c0, first_n, first_n),
        store(root, "set1-run", c1, second_n, 0),
        store(root, "mem-run", other, 10, 0),
    ]


def test_disjoint_cache_sets_keep_their_weight(tmp_path):
    result = combine(cache_sets(tmp_path))
    print(
        "equal-sized disjoint zones, equal n:",
        result["weighted"]["estimate"],
        result["weighted"]["weights"],
    )
    assert result["weighted"]["estimate"] == pytest.approx(1 / 3)


def test_disjoint_cache_sets_subtotal_uses_size(tmp_path):
    r = combine(cache_sets(tmp_path, 90, 10), groups={"cache_l1d": "cache"})
    subgroup = r.get("groups", {}).get("cache", {}).get("estimate")
    print(
        "equal-sized cache sets, n=90 and 10; subtotal:",
        subgroup,
        "total:",
        r["weighted"]["estimate"],
    )
    assert subgroup == pytest.approx(0.5)


def test_a_fixed_hart_census_has_the_actual_design_size(tmp_path):
    c = campaign(
        tmp_path,
        "hart",
        RegisterCampaign,
        **REG,
        num_cores=4,
        target_core=2,
        sampling_with_replacement=False,
    )
    fs = c._generate_faultlist()
    assert {f.target_core for f in fs} == {2}
    assert len({fault_identity(f, "riscv64") for f in fs}) == 16
    z = report(c)["zones"]["registers"]
    print(
        "fixed hart, one register, eight bits, two instants; distinct generated, reported sites, design:",
        len(fs),
        z["sites"],
        z.get("design_population"),
    )
    assert z.get("design_population") == 16


def test_a_fixed_harts_memory_slice_has_the_actual_design_size(tmp_path):
    c = campaign(
        tmp_path,
        "ram",
        MemoryCampaign,
        **MEM,
        simulator_backend="qemu",
        injection_mode="breakpoint",
        memory_start=0x200,
        memory_end=0x204,
        num_cores=4,
        target_core=2,
        memory_per_core=True,
        sampling_with_replacement=False,
    )
    c._memory_start, c._memory_end = 0x200, 0x204
    fs = c._generate_faultlist()
    assert {int(f.target_name, 0) for f in fs} == {0x202}
    assert len({fault_identity(f, "riscv64") for f in fs}) == 16
    z = report(c)["zones"]["memory"]
    print(
        "four bytes, one one-byte hart slice, eight bits, two instants; distinct generated, site count, design:",
        len(fs),
        z["sites"],
        z.get("design_population"),
    )
    assert z.get("design_population") == 16


def test_breakpoint_stack_live_alias_has_unknown_size(tmp_path):
    c = campaign(
        tmp_path,
        "stack",
        MemoryCampaign,
        **MEM,
        simulator_backend="qemu",
        injection_mode="breakpoint",
        memory_start=".stack-live",
        memory_end=".stack-live",
    )
    c._memory_start, c._memory_end = 0x10000, 0x20000
    assert c._is_stack_live()
    z = next(iter(report(c)["zones"].values()))
    print("memory_start: .stack-live reports", z)
    assert z["space"] is None


def test_same_fixed_pc_expressed_as_address_or_symbol_combines(tmp_path):
    a = campaign(tmp_path, "addr", RegisterCampaign, **REG, inject_at_addr=0x104)
    b = campaign(
        tmp_path,
        "symbol",
        MemoryCampaign,
        **MEM,
        simulator_backend="qemu",
        injection_mode="breakpoint",
        inject_at_symbol="kernel",
        memory_start=0x200,
        memory_end=0x210,
    )
    b._memory_start, b._memory_end = 0x200, 0x210
    a.window_hits = b.window_hits = {0x100: 2, 0x104: 10}
    assert {InjectionPointSelector(c).select_address() for c in (a, b)} == {0x104}
    dirs = [
        store(tmp_path, "addr-run", a, 10, 5),
        store(tmp_path, "symbol-run", b, 10, 0),
    ]
    print(
        "two current records for PC 0x104 with ten golden hits:",
        [
            json.loads((Path(d) / "sampling.json").read_text())["identity"][
                "injection_window"
            ]
            for d in dirs
        ],
    )
    assert combine(dirs)["weighted"]["estimate"] > 0


def test_fixed_pc_warning_matches_its_ten_hits(tmp_path):
    c = campaign(tmp_path, "addr", RegisterCampaign, **REG, inject_at_addr=0x104)
    c.window_hits = {0x104: 10}
    said = []
    check_sampling(c.config, warn=said.append)
    print("fixed-PC instant count", report(c)["instants"]["count"], "warnings", said)
    assert not any("every fault is at one fixed instant" in s for s in said)


def test_breakpoint_retry_cannot_turn_repeats_into_a_census(tmp_path):
    # The golden had two instructions. In the injection run only the second fires.
    # Replace the QEMU/GDB I/O only; keep the campaign retry loop and its result rows.
    c = campaign(
        tmp_path, "retry", RegisterCampaign, **REG, sampling_with_replacement=False
    )
    fs = c._generate_faultlist()
    assert len({fault_identity(f, "riscv64") for f in fs}) == 16
    c._start_qemu_for_injection = lambda **kw: None
    c._connect_gdb_for_injection = lambda: None
    c._restore_checkpoint = lambda: None
    c._cleanup_injection = lambda: None

    def arrive(pc, k):
        if pc == 0x100:
            raise CampaignExecutionError("program exited without hitting breakpoint")

    c._execute_to_injection_point = arrive
    c.inject_fault = lambda target, model, bit_position, **kw: (
        0,
        1 << bit_position,
        bit_position,
    )
    c._launch_serial_feeder = lambda: None
    c._get_completion_patterns = lambda: None
    c._execute_with_timeout = lambda **kw: ("", 0, False)
    c.injection_file_writer = SimpleNamespace(write_output=lambda *v: None)
    results = [BaseCampaign._run_single_injection_from_spec(c, f) for f in fs]
    assert all(r.exit_code == 0 and not r.error_message for r in results)
    landed = [
        (r.instruction_count, r.hit_instance, r.target_name, r.bit_position)
        for r in results
    ]
    affected = sum(r.bit_position < 4 for r in results)
    assert affected == 8
    assert len(landed) == 16 and len(set(landed)) == 8
    another = campaign(
        tmp_path,
        "reference",
        MemoryCampaign,
        **MEM,
        simulator_backend="qemu",
        injection_mode="breakpoint",
        memory_start=0x200,
        memory_end=0x201,
        sampling_with_replacement=False,
    )
    another._memory_start, another._memory_end = 0x200, 0x201
    r = combine(
        [
            store(tmp_path, "retry-run", c, len(results), affected),
            store(tmp_path, "ref-run", another, 16, 0),
        ]
    )
    print(
        "16 planned distinct,",
        len(set(landed)),
        "distinct stops, register FPC population",
        report(c)["zones"]["registers"].get("design_population"),
        "weight and variance",
        r["weighted"]["weights"],
        r["weighted"]["variance"],
    )
    assert r["weighted"]["variance"] > 0


@pytest.mark.parametrize("replacement", [False, True])
def test_known_icount_reference_variance(tmp_path, replacement):
    entries = []
    for i, section in enumerate([".data", ".bss"]):
        c = campaign(
            tmp_path,
            "zone" + str(i),
            MemoryCampaign,
            **MEM,
            section=section,
            simulator_backend="qemu",
            injection_mode="icount",
            num_injections=2500,
            sampling_with_replacement=(replacement if i else False),
        )
        c._memory_start, c._memory_end = 0x10000 + i * 256, 0x10100 + i * 256
        c.fim_init_icount, c.total_instructions = 1, 100000
        entries.append(store(tmp_path, "run" + str(i), c, 2500, 1250))
    observed = combine(entries)["weighted"]["variance"]
    n = 2500
    universe = 2048 * 100000
    expected = (
        (1 - n / universe + (1 if replacement else 1 - n / universe))
        * 0.5**2
        * 0.25
        / (n - 1)
    )
    print(
        "two equal QEMU icount zones; second with replacement",
        replacement,
        "variance, design reference:",
        observed,
        expected,
    )
    assert observed == pytest.approx(expected, rel=1e-12)


def test_explicit_gem5_timer_bounds_identify_the_design(tmp_path):
    # Both bounds are explicit, even with gem5's golden-probe policy available.
    from fim.core.gem5_simulator import Gem5SimulatorController

    cfg = {
        **CACHE,
        "min_instructions": 100,
        "max_instructions": 101,
        "num_injections": 512,
        "cache_set": 0,
        "cache_way": 0,
        "sampling_with_replacement": False,
    }
    c = campaign(tmp_path, "timer", CacheCampaign, **cfg)
    c._sim_controller = object.__new__(Gem5SimulatorController)
    assert c._sim_controller.derives_timer_window_from_probes
    c.fim_init_icount, c.total_instructions = 120, 10000
    fs = c._generate_faultlist()
    assert {f.instruction_count for f in fs} == {100, 101}
    assert {(f.cache_set, f.cache_way) for f in fs} == {(0, 0)}
    assert len({fault_identity(f, "riscv64") for f in fs}) == 512
    pop = report(c)
    z = pop["zones"]["cache_l1d"]
    print(
        "gem5 explicit timer covariance: two instants, 64 bytes x 8 bits, n=512, reported N:",
        z.get("design_population"),
        pop["instants"],
    )
    assert z.get("design_population") == 1024


def test_original_breakpoint_histogram_with_loaded_elf(tmp_path):
    c = campaign(
        tmp_path,
        "original",
        MemoryCampaign,
        **MEM,
        simulator_backend="qemu",
        injection_mode="breakpoint",
        section=".stack-live",
    )
    c._memory_start, c._memory_end = 0x80010000, 0x80020000
    c.window_hits = {0x80000100: 1000, 0x80000104: 500}
    pop = report(c)
    assert pop["instants"]["count"] == 1500
    assert pop["zones"][".stack-live"]["sites"] is None
