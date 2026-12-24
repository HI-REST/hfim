# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The sampling View: the `sampling:` block and what it may be combined with.

A campaign with `sampling:` runs statistical fault injection: it draws
`num_injections` faults up front from the seed (the cap), runs them in index
order and stops at the first checkpoint where the confidence interval of the
monitored outcome is narrower than the margin. The arithmetic is in
fim/analysis/sampling.py; this module decides, for every other campaign
setting, whether the combination is supported, refused or accepted with a
warning. Each decision is one row of the matrix in
docs/manual/statistical-sampling.md, and tests/test_sampling_matrix.py has a
test per row. Without `sampling:` nothing here runs and a campaign behaves
exactly as before.
"""

from __future__ import annotations

import warnings
from typing import Any, Callable, Mapping, Optional

from fim.analysis.sampling import INTERVALS, SILICON, SamplingRule, leveugle_sample_size

SAMPLING_FIELDS = frozenset({"margin", "confidence", "outcome", "min_injections",
                             "batch", "strata", "interval"})
STRATA = ("none", "by_size", "neyman")
OUTCOMES = SILICON + ("failure", "all")
DEFAULTS = {"margin": 0.01, "confidence": 0.95, "outcome": "sdc",
            "min_injections": 300, "batch": 200, "strata": "by_size",
            "interval": "wilson"}

# gem5 targets whose fault site gem5 picks with its own generator, which
# every injection process seeds the same way: the injections would not be
# independent draws from the target, so no interval computed from them
# means what it says. The faultMask-consuming ones still take the line or
# entry from gem5 (only the bit comes from the faultlist).
GEM5_CHOSEN_SITE = frozenset({
    "cache_tag", "cache_tag_parity", "coherence", "branch_pred", "tlb",
    "phys_reg", "rename_map", "rob", "lsq",
    "ruby_mshr", "ruby_tbe", "ruby_directory", "ruby_message_buffer",
    "nvm_tags",
})
CACHE_LEVELS = ("cache_l1d", "cache_l1i", "cache_l2")
ECC_PARITY = ("ecc_parity_l1d", "ecc_parity_l1i", "ecc_parity_l2")


def _error(message: str) -> Exception:
    from fim.utils.config import ConfigValidationError
    return ConfigValidationError(message)


def _target(config: Mapping[str, Any]) -> Optional[str]:
    ft = config.get("fault_target")
    if ft:
        return str(ft)
    tt = config.get("target_types")
    if isinstance(tt, list) and tt:
        return str(tt[0])
    return None


def sampling_rule(config: Mapping[str, Any]) -> Optional[SamplingRule]:
    """The campaign's stop rule, or None without `sampling:`. The cap is
    num_injections. Call check_sampling first; this only reads."""
    block = config.get("sampling")
    if block is None:
        return None
    values = {**DEFAULTS, **dict(block)}
    return SamplingRule(
        margin=float(values["margin"]), confidence=float(values["confidence"]),
        outcome=str(values["outcome"]), min_injections=int(values["min_injections"]),
        batch=int(values["batch"]), strata=str(values["strata"]),
        interval=str(values["interval"]), cap=int(config.get("num_injections") or 0))


def _number(block, key, lo, hi, what):
    v = block.get(key, DEFAULTS[key])
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo < v < hi):
        raise _error(f"sampling.{key} must be {what}, got {v!r}")
    return float(v)


def _count(block, key):
    v = block.get(key, DEFAULTS[key])
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise _error(f"sampling.{key} must be an integer >= 1, got {v!r}")
    return v


def check_sampling(config: Mapping[str, Any],
                   warn: Callable[[str], None] = None) -> None:
    """Refuse a `sampling:` block that cannot give a valid estimate, and warn
    where a setting changes what the estimate means. No-op without one."""
    if warn is None:
        def warn(message):
            warnings.warn(message, stacklevel=3)
    block = config.get("sampling")
    if block is None:
        return
    if not isinstance(block, Mapping):
        raise _error(f"sampling must be a mapping of {sorted(SAMPLING_FIELDS)}, got {block!r}")
    unknown = set(block) - SAMPLING_FIELDS
    if unknown:
        raise _error(f"sampling: unknown key(s) {sorted(unknown)}; it accepts "
                     f"{sorted(SAMPLING_FIELDS)}. Zone sizes are never stated: they "
                     f"come from the ELF, the register set or the cache geometry")

    # -- the block itself ----------------------------------------------------
    margin = _number(block, "margin", 0.0, 0.5, "a number in (0, 0.5)")
    confidence = _number(block, "confidence", 0.0, 1.0, "a number in (0, 1)")
    min_injections = _count(block, "min_injections")
    _count(block, "batch")
    outcome = block.get("outcome", DEFAULTS["outcome"])
    if outcome not in OUTCOMES:
        raise _error(
            f"sampling.outcome must be one of {list(OUTCOMES)}, got {outcome!r}. "
            f"unknown and infrastructure_failure describe the framework, not the "
            f"chip, and are excluded from every estimate")
    interval = block.get("interval", DEFAULTS["interval"])
    if interval not in INTERVALS:
        raise _error(f"sampling.interval must be one of {list(INTERVALS)}, got {interval!r}. "
                     f"The Wald interval is not offered: its coverage fails near 0 and 1 "
                     f"(Brown, Cai, DasGupta 2001), where SDC rates are")
    strata = block.get("strata", DEFAULTS["strata"])
    if strata not in STRATA:
        raise _error(f"sampling.strata must be one of {list(STRATA)}, got {strata!r}")
    if strata == "neyman":
        raise _error(
            "sampling.strata: neyman needs a pilot estimate of each zone's rate, and a "
            "running campaign has none. Run the zones first (strata: by_size), then "
            "`hfim sampling combine <runs> --allocate neyman --margin E` prints the "
            "injections per zone for the follow-up campaigns")

    # -- num_injections is the cap ------------------------------------------
    cap = config.get("num_injections")
    if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
        raise _error("sampling needs num_injections, the cap: the most faults the "
                     f"campaign may run, got {cap!r}")
    if min_injections > cap:
        raise _error(f"sampling.min_injections ({min_injections}) exceeds the cap, "
                     f"num_injections ({cap})")
    planned = leveugle_sample_size(margin, confidence, 0.5)
    if cap < planned:
        warn(f"sampling: the cap num_injections={cap} is below the Leveugle size "
             f"{planned} for margin {margin} at {confidence:.0%} with p = 0.5; the "
             f"campaign stops on the margin only if the rate is far from 0.5, else "
             f"it ends with stop reason cap_reached")

    # -- replay and explicit fault lists ------------------------------------
    if config.get("faultlist_csv"):
        raise _error(
            "sampling cannot run a faultlist_csv: a replayed list was not drawn at "
            "random from the target, so stopping on it gives no valid estimate. To "
            "reproduce a sampled campaign, replay its injections.csv without sampling: "
            "it holds exactly the rows that ran (metadata.json has the stop index "
            "and reason)")
    if config.get("injection_icounts"):
        raise _error(
            "sampling cannot use injection_icounts: the instants are a fixed list, not "
            "a random draw over the window. Remove injection_icounts, or remove sampling "
            "and run the list as a fixed campaign")

    backend = str(config.get("simulator_backend") or "qemu")
    if backend == "rtl":
        from fim.core.rtl_plan import SAMPLING_REFUSED
        raise _error(SAMPLING_REFUSED)
    if backend == "ovp":
        raise _error(
            f"sampling does not run on the {backend.upper()} backend: its replay loop runs an "
            f"explicit fault list row by row and has no seeded draw to stop on")

    target = _target(config)
    if target == "csr":
        raise _error("sampling cannot target csr: CSR faults come only from an explicit "
                     "faultlist_csv")
    if target in GEM5_CHOSEN_SITE:
        raise _error(
            f"sampling cannot target {target}: gem5 picks the fault site of this target "
            f"with its own generator, seeded the same in every injection process, so "
            f"the injections are not independent random draws and no interval over "
            f"them is valid. Use a register, memory or cache_l1d/l1i/l2 target")
    is_cache = target in CACHE_LEVELS or target in ECC_PARITY
    if is_cache and backend == "gem5-ruby":
        raise _error(
            "sampling cannot target a cache on gem5-ruby: the Ruby script takes no "
            "cache cell from the faultlist, so gem5 picks it and the draws are not the "
            "campaign's. Use simulator_backend: gem5 (classic caches)")

    # -- zones (strata) -----------------------------------------------------
    sweep = config.get("cache_level_sweep")
    lines = config.get("cache_lines") or "valid"
    if sweep and len(sweep) > 1:
        if strata == "by_size" and lines == "valid":
            raise _error(
                "sampling.strata: by_size cannot weight a cache_level_sweep with "
                "cache_lines: valid: the zone of each level is its valid lines at the "
                "injection, whose size only gem5 sees. Use cache_lines: all (every cell, "
                "weighted by the cache geometry), strata: none, or one campaign per level")
        if strata == "none":
            warn("sampling.strata: none with cache_level_sweep: the levels are drawn in "
                 "turn, so the pooled rate weights every level equally, not by its size. "
                 "Use strata: by_size for a rate per bit of the hierarchy")

    # -- settings that change what the estimate means -----------------------
    if is_cache and lines == "valid":
        warn("sampling with cache_lines: valid estimates the rate over faults in lines "
             "that hold data at the injection (a conditioned population), not over every "
             "cell of the cache; the report says so")
    if config.get("cache_set") is not None or config.get("cache_way") is not None:
        warn("sampling with a fixed cache_set or cache_way estimates the rate of that "
             "slot only; the report names the restriction")
    for key in ("inject_at_addr", "inject_at_symbol", "inject_at_instruction"):
        if config.get(key) is None:
            continue
        if config.get("injection_mode") == "breakpoint" and key != "inject_at_instruction":
            warn(f"sampling with {key}: every fault is at one fixed PC, drawn among that "
                 f"PC's golden executions, so the estimate is the rate at that instruction "
                 f"only, not over the run")
        else:
            warn(f"sampling with {key}: every fault is at one fixed instant, so the "
                 f"estimate is the rate at that instant only, not over the run")
    if config.get("memory_random_fallback") is True:
        warn("sampling with memory_random_fallback: gem5 draws the address, so the "
             "population is all of DRAM as gem5 sees it and the address of entry i "
             "is not reproducible from the seed; the outcome rate is still a valid "
             "estimate over that population")
    live_stack = ".stack-live" in (config.get("section"), config.get("memory_start"))
    mode = config.get("injection_mode")
    if live_stack and mode == "breakpoint":
        warn("sampling with section: .stack-live in breakpoint mode: the address is "
             "redrawn inside the live stack when the fault fires, so entry i's address "
             "is not fixed by the seed; the stopped prefix still matches a fixed run "
             "in every faultlist field")
    if mode == "breakpoint" and not live_stack:
        warn("sampling in breakpoint mode: with the golden run's hit counts the instant "
             "is an executed instruction of the window drawn uniformly (a PC by its hit "
             "count, then one of its hits); a fixed PC or an executed fim_breakpoint "
             "marker limits it to that PC's hits, and without hit counts it is a 2-byte "
             "aligned address of the window, which is not a draw over executed "
             "instructions. The report names the draw that ran")
    num_cores = int(config.get("num_cores") or 1)
    if num_cores > 1 and backend == "qemu":
        warn("sampling on multicore QEMU: QEMU SMP is not bit-exact across runs, so a "
             "fixed run with the same seed has the same faults but possibly different "
             "outcomes; the estimate is valid, the replay of one row is not exact")
    if outcome == "detected" and not config.get("detection_string"):
        warn("sampling.outcome: detected without detection_string: only fim_exit(1) "
             "counts as detected; a benchmark that never calls it gives 0 detections "
             "and the report gives the rule-of-three bound")


def describe(rule: SamplingRule) -> str:
    return (f"sampling: stop when the {rule.interval} interval of {rule.outcome} is "
            f"within +/-{rule.margin} at {rule.confidence:.0%}, checked at "
            f"{rule.min_injections} and every {rule.batch} after, cap {rule.cap}")
