# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a sampled campaign reports, and the weighted total over campaigns.

campaign_population() reads the size of every zone a campaign draws from,
from the same values the faultlist builder draws with: the register pool and
its width, the memory range and its access size, the cache geometry. Nothing
is typed by hand. sampling_report() turns the outcomes of the stopped prefix
into an estimate per outcome with its interval. combine() joins separate
per-zone campaigns into one stratified total weighted by zone size, and
refuses campaigns that do not share the binary, the golden, the fault model,
the backend and the injection window.
"""

from __future__ import annotations

import json
import math
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fim.analysis.sampling import (SILICON, Stratum, interval, leveugle_sample_size,
                                   neyman_allocation, outcome_counts,
                                   proportional_allocation, rule_of_three,
                                   stratified_estimate, stratified_sample_size)

from fim.analysis.classifier import REPORT_OUTCOME_ORDER
from fim.campaigns.fault_plan import STACK_LIVE_SECTION as STACK_LIVE

# Always reported: the outcomes every campaign can produce, then `failure`.
# The target-specific outcomes (latent lines, ECC and tag verdicts, ...) are
# reported when the campaign produced them.
REPORTED = tuple(o for o in REPORT_OUTCOME_ORDER if o in SILICON) + ("failure",)


def _reported(counts: Mapping[str, int], rule_outcome: Optional[str] = None) -> List[str]:
    extra = [o for o in SILICON if o not in REPORTED
             and (counts.get(o) or o == rule_outcome)]
    return list(REPORTED[:-1]) + extra + ["failure"]


# ---------------------------------------------------------------------------
# Population
# ---------------------------------------------------------------------------

def _instants(campaign: Any, plan: Any) -> Dict[str, Any]:
    """How many instants the injection point is drawn from, and how."""
    mode = plan.injection_mode
    if mode == "breakpoint":
        # The selector that draws the instant says what it draws from.
        from fim.campaigns.injection_point_selector import InjectionPointSelector
        try:
            draw = InjectionPointSelector(campaign, plan).describe_breakpoint_draw()
        except Exception as e:
            return {"count": None, "how": f"breakpoint: the draw could not be resolved ({e})",
                    "uniform": False, "strategy": None}
        draw.pop("support", None)
        return draw
    if plan.inject_at_addr is not None or plan.inject_at_symbol is not None:
        return {"count": 1, "how": "one fixed instant (inject_at_addr / inject_at_symbol)"}
    lo = int(getattr(campaign, "fim_init_icount", 0) or 0)
    hi = int(getattr(campaign, "total_instructions", 0) or 0)
    if mode != "icount":
        if plan.min_instructions:
            lo = int(plan.min_instructions)
        if plan.max_instructions is not None:
            hi = int(plan.max_instructions)
    if hi > lo:
        # icount draws exactly this window (injection_point_selector.py). A
        # timer or stepi window can come from the backend's probes instead,
        # so it is not claimed to be the set the draws are uniform over.
        # With both bounds stated, the selector draws exactly [min, max]
        # whatever the backend's probes say.
        explicit = bool(plan.min_instructions) and plan.max_instructions is not None
        return {"count": hi - lo + 1, "how": f"{mode}: instruction count uniform in [{lo}, {hi}]",
                "uniform": mode == "icount" or explicit}
    return {"count": None, "how": f"{mode}: window not known before the run"}


def _bit_width(campaign: Any, plan: Any, target_type: str, default: int) -> int:
    """The width the fault list draws from (the builder's own rule)."""
    from fim.campaigns.faultlist_builder import fault_draw_width
    cap = None
    capper = getattr(campaign, "_backend_bit_width_cap", None)
    if callable(capper):
        try:
            cap = capper(target_type)
        except Exception:
            cap = None
    return fault_draw_width(plan, target_type, int(plan.memory_access_size or 1),
                            cap=cap or None, default=default)


def _fault_space(bits: int, k: int) -> int:
    return math.comb(bits, k) if k > 1 else bits


def _harts(config: Mapping[str, Any], plan: Any, every: bool = False) -> Optional[List[int]]:
    """The harts the faultlist builder draws among (core_candidates), or
    with `every` all harts of the cluster (the memory_per_core slices).
    None when board.yaml cannot say."""
    if plan.num_cores <= 1:
        return [0]
    from fim.utils.board import core_candidates
    try:
        if every:
            from dataclasses import replace
            from fim.utils.board_view import board_settings
            return core_candidates(replace(board_settings(dict(config)), target_core=None))
        return core_candidates(dict(config))
    except Exception:
        return None


def campaign_population(campaign: Any, config: Mapping[str, Any]) -> Dict[str, Any]:
    """{zones: {name: {sites, bits_per_site, faults_per_site, space,
    population, design_population}}, instants, notes}. population = space x
    instants when both are known (Leveugle's N), else None.
    design_population is the number of distinct faults the zone's draws are
    uniform over, when HFIM knows it: population, unless the instant draw is
    not uniform over the counted instants, the zone is a conditioned
    population (cache_lines: valid) or each hart has its own window. It is
    what a finite population correction divides by; the zone's weight
    stays its space.

    Each zone carries `pinned`: the coordinates that choose part of the
    target (the harts drawn among, a memory_per_core slice, a cache set
    or way). Two zones of the same name and size with other coordinates
    are disjoint strata, so combine() tells them apart by it."""
    from fim.campaigns.fault_plan import fault_plan
    plan = fault_plan(config)
    targets = plan.target_types if isinstance(plan.target_types, list) else [plan.target_types]
    target = plan.fault_target or (targets[0] if targets else None)
    instants = _instants(campaign, plan)
    k = max(1, int(plan.multi_bit_count or 1))
    zones: Dict[str, Dict[str, Any]] = {}
    notes: List[str] = []
    conditioned = False
    pinned: Dict[str, Any] = {}
    drawn = _harts(config, plan)
    harts: Optional[int] = len(drawn) if drawn is not None else None
    if plan.num_cores > 1:
        pinned["harts"] = drawn
        if target != "memory":
            notes.append(f"the hart is drawn among {drawn if drawn is not None else 'harts board.yaml does not name'}; "
                         f"each of their copies of the target is a site")
    # A backend whose harts each have their own window draws the instant in
    # the drawn hart's window (fim/campaigns/faultlist_builder.py), so the
    # faults are not uniform over sites x one window.
    per_hart_windows = (plan.num_cores > 1 and callable(getattr(
        getattr(campaign, "_sim_controller", None), "hart_windows", None)))

    if target == "register":
        regs = list(getattr(campaign, "_target_registers", None) or plan.target_registers or [])
        width = _bit_width(campaign, plan, "register", 64)
        zones["registers"] = {"sites": len(regs) * harts if harts else None,
                              "bits_per_site": width, "what": ", ".join(regs)}
    elif target == "memory":
        width = _bit_width(campaign, plan, "memory", 8 * int(plan.memory_access_size or 1))
        name = plan.target_variable or plan.section or "memory"
        start = getattr(campaign, "_memory_start", None)
        end = getattr(campaign, "_memory_end", None)
        if plan.memory_random_fallback or start is None or end is None:
            zones[str(name)] = {"sites": None, "bits_per_site": width,
                                "what": "gem5 draws the address over its DRAM"}
        else:
            access = int(plan.memory_access_size or 1)
            a0 = (start + access - 1) // access * access
            a1 = end // access * access
            zones[str(name)] = {"sites": max(0, (a1 - a0) // access), "bits_per_site": width,
                                "what": f"0x{start:x}..0x{end:x}, {access}-byte words"}
            if plan.num_cores > 1 and plan.memory_per_core:
                # The address is moved into the drawn hart's slice
                # (faultlist_builder._into_core_slice): one slice per hart
                # of the cluster, only the drawn harts' slices are hit.
                slices = _harts(config, plan, every=True)
                size = end - start
                if (slices and drawn is not None and not size % len(slices)
                        and not (size // len(slices)) % access):
                    width_b = size // len(slices)
                    zones[str(name)]["sites"] = len(drawn) * (width_b // access)
                    zones[str(name)]["what"] += (f", the {width_b}-byte slice of hart(s) "
                                                 f"{', '.join(map(str, drawn))}")
                    pinned["slice_bytes"] = width_b
                else:
                    zones[str(name)]["sites"] = None
                    notes.append("memory_per_core: the target does not split into one equal "
                                 "slice per hart, so the zone is not sized")
            stack_live = (plan.section == STACK_LIVE
                          or str(config.get("memory_start", "")) == STACK_LIVE)
            if stack_live and plan.injection_mode == "breakpoint":
                # The address is redrawn in [sp, stack top) when the fault
                # fires, so the zone's size changes with the instant. The
                # range known at setup is the whole static reservation.
                zones[str(name)] = {
                    "sites": None, "bits_per_site": width,
                    "what": (f"the live stack [sp at the injection, 0x{end:x}), "
                             f"{access}-byte words; its size changes with the instant "
                             f"(static reservation 0x{start:x}..0x{end:x}, "
                             f"{end - start} bytes)")}
                notes.append(".stack-live in breakpoint mode: each fault lands in the stack "
                             "that is live when it fires, so the zone has no single size")
            elif stack_live:
                notes.append(".stack-live: the size is the golden run's stack pointer "
                             "envelope; at an instant only the live part of it can be hit")
    elif target in ("cache_l1d", "cache_l1i", "cache_l2") or str(target).startswith("ecc_parity_"):
        levels = list(plan.cache_level_sweep or []) or [str(target).split("_")[-1]]
        width = _bit_width(campaign, plan, "cache", 8)
        geom_of = getattr(campaign, "_cache_geometry", None)
        for level in levels:
            geom = geom_of(level) if callable(geom_of) else None
            if not geom:
                zones[f"cache_{level}"] = {"sites": None, "bits_per_site": width,
                                           "what": "geometry not known"}
                continue
            sets = 1 if plan.cache_set is not None else geom["n_sets"]
            ways = 1 if plan.cache_way is not None else geom["n_ways"]
            what = f"{sets} sets x {ways} ways x {geom['line_size']} bytes"
            fixed = [f"{k} {v}" for k, v in (("set", plan.cache_set), ("way", plan.cache_way))
                     if v is not None]
            if fixed:
                what = f"{', '.join(fixed)}: {what}"
            zones[f"cache_{level}"] = {
                "sites": sets * ways * geom["line_size"] * harts if harts else None,
                "bits_per_site": width, "what": what}
        if plan.cache_set is not None:
            pinned["cache_set"] = plan.cache_set
        if plan.cache_way is not None:
            pinned["cache_way"] = plan.cache_way
        lines = plan.cache_lines or "valid"
        if lines == "valid" and not (plan.cache_set is not None or plan.cache_way is not None):
            conditioned = True
            notes.append("cache_lines: valid: every fault hits a line that holds data at the "
                         "injection, so the estimate refers to that conditioned population; "
                         "the size above is every cell, an upper bound on it")
        if plan.cache_set is not None or plan.cache_way is not None:
            notes.append(f"restricted to cache_set={plan.cache_set}, cache_way={plan.cache_way}")
    else:
        zones[str(target)] = {"sites": None, "bits_per_site": None, "what": "not sized"}

    for z in zones.values():
        bits = z.get("bits_per_site")
        z["faults_per_site"] = _fault_space(bits, k) if bits else None
        z["space"] = (z["sites"] * z["faults_per_site"]
                      if z.get("sites") is not None and z.get("faults_per_site") else None)
        z["population"] = (z["space"] * instants["count"]
                           if z["space"] is not None and instants["count"] else None)
        z["design_population"] = (z["population"] if instants.get("uniform")
                                  and not conditioned and not per_hart_windows else None)
        z["pinned"] = dict(pinned)
    if k > 1:
        notes.append(f"multi_bit_count={k}: a fault is a set of {k} distinct bits of one "
                     f"site, so a site holds C(bits, {k}) faults")
    if plan.injection_pc_exclude and plan.injection_mode != "breakpoint":
        notes.append(f"injection_pc_exclude has no effect in {plan.injection_mode} mode; "
                     f"it only filters the breakpoint draw")
    out = {"zones": zones, "instants": instants, "notes": notes,
           "with_replacement": bool(plan.sampling_with_replacement)}
    if plan.injection_mode == "breakpoint":
        # A breakpoint that does not fire is retried with a new PC and hit
        # (base_campaign.py), drawn without excluding the faults already
        # done, so the completed rows can repeat a fault.
        out["redraws_on_miss"] = True
    return out


def fault_populations(population: Mapping[str, Any]) -> tuple:
    """({zone: N or None}, notes): what each zone's finite population
    correction divides by. A zone gets one only when the campaign drew
    without replacement and its design_population is known. A zone drawn
    without replacement from a set HFIM cannot size gets None and a note:
    its variance is then not corrected, which overstates it."""
    zones = population.get("zones") or {}
    if population.get("with_replacement", True):
        return {name: None for name in zones}, []
    if population.get("redraws_on_miss"):
        return {name: None for name in zones}, [
            "breakpoint mode retries a breakpoint that does not fire with a new PC and hit, "
            "drawn without excluding the faults already done, so the rows are not distinct "
            "faults drawn without replacement and the variance has no finite population "
            "correction (it is overstated, not understated)"]
    out: Dict[str, Any] = {}
    notes: List[str] = []
    for name, z in zones.items():
        out[name] = z.get("design_population") or None
        if out[name] is None:
            notes.append(f"zone {name} was drawn without replacement, but the set of faults "
                         f"its draws are uniform over is not known, so its variance has no "
                         f"finite population correction (it is overstated, not understated)")
    return out, notes


def zone_name(target_name: str, zones: Sequence[str]) -> str:
    """The zone a faultlist entry belongs to: its target_name, or for a
    cache level sweep the cache_<level> zone it names."""
    t = str(target_name)
    return f"cache_{t}" if f"cache_{t}" in zones else t


# ---------------------------------------------------------------------------
# The report of one campaign
# ---------------------------------------------------------------------------

def _estimates(outcomes: Sequence[str], confidence: float, method: str,
               rule_outcome: Optional[str] = None) -> Dict[str, dict]:
    counts, valid, _ = outcome_counts(outcomes)
    out = {}
    for o in _reported(counts, rule_outcome):
        x = valid - counts["masked"] if o == "failure" else counts[o]
        ci = interval(x, valid, confidence, method).as_dict()
        if x == 0 and valid:
            ci["rule_of_three_upper"] = rule_of_three(valid, confidence)
        out[o] = ci
    return out


def sampling_report(record: Mapping[str, Any], outcomes: Sequence[str],
                    population: Mapping[str, Any], zone_of_rows: Sequence[str],
                    config: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The `sampling` block of metadata.json and sampling.json."""
    rule = record["rule"]
    conf, method = rule["confidence"], rule["interval"]
    counts, valid, excluded = outcome_counts(outcomes)
    zones = dict(population.get("zones") or {})
    report: Dict[str, Any] = {
        **record,
        "n": len(outcomes), "valid": valid,
        "excluded_framework_rows": excluded,
        "counts": counts,
        "estimates": _estimates(outcomes, conf, method, rule["outcome"]),
        "population": population,
        "leveugle_n_p05": leveugle_sample_size(rule["margin"], conf, 0.5),
    }
    fpc, fpc_notes = fault_populations(population)
    finite = [n for n in fpc.values() if n]
    if len(zones) == 1 and finite:
        report["leveugle_n_p05_finite"] = leveugle_sample_size(
            rule["margin"], conf, 0.5, population=int(finite[0]))
    notes = list(population.get("notes") or []) + fpc_notes
    if len(zones) > 1:
        names = list(zones)
        sizes = {n: zones[n].get("space") for n in names}
        if rule["strata"] == "by_size" and all(sizes.values()):
            report["stratified"] = {}
            for o in _reported(counts, rule["outcome"]):
                strata = []
                for n in names:
                    sub = [out for out, z in zip(outcomes, zone_of_rows)
                           if zone_name(z, names) == n]
                    c, v, _ = outcome_counts(sub)
                    x = v - c["masked"] if o == "failure" else c[o]
                    strata.append(Stratum(n, sizes[n], x, v, fpc.get(n)))
                report["stratified"][o] = stratified_estimate(strata, conf, method).as_dict()
            notes.append("zones weighted by size in bits (strata: by_size); the totals "
                         "under `stratified` are the population estimates")
        else:
            notes.append("strata: none: the pooled rate weights every zone by the "
                         "injections it got, not by its size")
    else:
        notes.append("one zone: strata has nothing to weight; the estimate is the "
                     "simple random sample's")
    report["notes"] = notes
    return report


def write_sampling_json(out_dir: str, report: Mapping[str, Any]) -> str:
    path = os.path.join(out_dir, "sampling.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(report, f, indent=2, default=str)
    os.replace(tmp, path)
    return path


def format_text(report: Mapping[str, Any]) -> str:
    """The sampling section of results.txt."""
    rule = report["rule"]
    lines = ["", "STATISTICAL SAMPLING", "=" * 60,
             f"Rule: {rule['outcome']} within +/-{rule['margin']} at "
             f"{rule['confidence']:.0%} ({rule['interval']}), checkpoints from "
             f"{rule['min_injections']} every {rule['batch']}, cap {report['cap']}",
             f"Stopped at {report['stop_index']}: {report['stop_reason']} "
             f"(binding outcome {report.get('binding_outcome')}, "
             f"{report.get('discarded_past_stop', 0)} runs past the stop discarded)",
             f"Valid injections: {report['valid']} "
             f"(+{report['excluded_framework_rows']} framework rows excluded)",
             f"Leveugle n for this margin at p=0.5: {report['leveugle_n_p05']}", "",
             f"{'outcome':<10} {'p-hat':>8} {'lower':>8} {'upper':>8} {'+/-':>8}"]
    for o, ci in report["estimates"].items():
        extra = f"  (rule of three: <= {ci['rule_of_three_upper']:.5f})" \
            if "rule_of_three_upper" in ci else ""
        lines.append(f"{o:<10} {ci['estimate']:>8.5f} {ci['lower']:>8.5f} "
                     f"{ci['upper']:>8.5f} {ci['half_width']:>8.5f}{extra}")
    if "stratified" in report:
        lines += ["", "Weighted by zone size (strata: by_size):"]
        for o, est in report["stratified"].items():
            ci = est["interval"]
            lines.append(f"{o:<10} {est['estimate']:>8.5f} {ci['lower']:>8.5f} "
                         f"{ci['upper']:>8.5f} {ci['half_width']:>8.5f}")
    lines += ["", "Zones:"]
    for name, z in (report["population"].get("zones") or {}).items():
        lines.append(f"  {name}: {z.get('what')}; sites={z.get('sites')}, "
                     f"faults/site={z.get('faults_per_site')}, population={z.get('population')}")
    inst = report["population"].get("instants") or {}
    lines.append(f"  instants: {inst.get('how')}")
    for n in report.get("notes") or []:
        lines.append(f"Note: {n}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Several per-zone campaigns -> one weighted total
# ---------------------------------------------------------------------------

class CombineRefused(ValueError):
    pass


def _load(run_dir: str) -> Dict[str, Any]:
    def j(name):
        p = os.path.join(run_dir, name)
        if not os.path.isfile(p):
            return {}
        with open(p) as f:
            return json.load(f)
    meta = j("metadata.json")
    if not meta:
        raise CombineRefused(f"{run_dir}: no metadata.json; is it a finished campaign?")
    return {"dir": run_dir, "meta": meta, "prov": j("provenance.json"),
            "record": j("sampling.json") or meta.get("sampling") or {}}


def campaign_identity(provenance_inputs: Mapping[str, Any], fault_model: Any,
                      backend: Any, multi_bit_count: Any,
                      instants: Mapping[str, Any],
                      artifacts: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """What must agree for separate campaigns to be strata of one
    population. Recorded in sampling.json when a campaign writes it."""
    bench = (provenance_inputs or {}).get("benchmark") or {}
    # The golden is the artifact record the campaign ran against
    # (provenance.json artifacts): its full key, else its short key.
    arts = artifacts or {}
    record = ((arts.get("records") or {}).get("golden") or {})
    golden = (record.get("record_key_full") or arts.get("golden_key")
              or ((provenance_inputs or {}).get("golden_run") or {}).get("trace_json"))
    return {
        "binary": bench.get("elf_image_sha256") or bench.get("elf_sha256"),
        "golden": golden,
        "fault_model": fault_model,
        "backend": backend,
        "multi_bit_count": multi_bit_count,
        "injection_window": (instants or {}).get("how"),
    }


def _identity(run: Mapping[str, Any]) -> Dict[str, Any]:
    ident = (run["record"] or {}).get("identity")
    if ident:
        return ident
    prov = run["prov"] or {}
    meta = run["meta"]
    return campaign_identity(prov.get("inputs") or {}, meta.get("fault_model"), None,
                             meta.get("multi_bit_count"),
                             ((run["record"].get("population") or {}).get("instants")))


# How records before the report named the breakpoint draw that ran spelled
# the window (the fixed-PC one also in breakpoint mode).
_OLD_BREAKPOINT_WINDOWS = ("breakpoint: a static PC of the window uniformly",
                           "one fixed instant (inject_at_addr / inject_at_symbol)")


def combine(run_dirs: Sequence[str], outcome: str = "sdc", confidence: float = 0.95,
            method: str = "wilson", groups: Optional[Mapping[str, str]] = None,
            allocate: Optional[str] = None, margin: Optional[float] = None) -> Dict[str, Any]:
    """Weighted total of separate campaigns, one zone each, by zone size.

    Refuses unless every campaign has the same binary hash, golden, fault
    model, backend, multi_bit_count and injection window: only then are the
    zones strata of one population and their sizes comparable weights.
    `groups` maps a zone name to a report group (.data and .bss as "data"):
    each group gets a subtotal weighted by size within the group, and the
    total, its interval and any allocation stay on the original zones.
    A zone drawn without replacement is corrected by its design population
    (fault_populations()), never by its size in bits. `allocate`
    (proportional or neyman) with
    `margin` prints the injections per zone a follow-up needs, Neyman with
    these campaigns as the pilot [C77 5.5, R23].
    """
    if len(run_dirs) < 2:
        raise CombineRefused("combine needs at least two campaigns, one per zone")
    runs = [_load(d) for d in run_dirs]
    ids = [_identity(r) for r in runs]
    for key in ("binary", "golden", "fault_model", "backend", "multi_bit_count",
                "injection_window"):
        values = {json.dumps(i[key], sort_keys=True, default=str) for i in ids}
        if any(i[key] in (None, "") for i in ids) and key in ("binary", "golden"):
            raise CombineRefused(
                f"cannot combine: the {key} of a campaign is not recorded "
                f"({[r['dir'] for r, i in zip(runs, ids) if not i[key]]}), so it cannot be "
                f"checked to be the same population")
        if len(values) > 1:
            hint = ""
            if key == "injection_window" and any(
                    str(i[key]).startswith(_OLD_BREAKPOINT_WINDOWS) for i in ids):
                hint = (". A breakpoint record written by an earlier version names a draw "
                        "that did not run; combine it only with records of its own version")
            raise CombineRefused(
                f"cannot combine: the campaigns differ in {key} "
                f"({sorted(values)}). Zones are strata of one population only with the "
                f"same binary, golden, fault model, backend and injection window{hint}")
    # The strata are the zones themselves. A second campaign of the same
    # zone (same name, range, size and pinned coordinates: harts, memory
    # slice, cache set and way) adds draws to it; a zone that differs in
    # any of them is another stratum.
    atoms: Dict[Any, Dict[str, Any]] = {}
    notes: List[str] = []
    for r in runs:
        samp = r["record"]
        population = samp.get("population") or {}
        pzones = population.get("zones") or {}
        if len(pzones) != 1:
            raise CombineRefused(f"{r['dir']}: combine takes campaigns of one zone each; "
                                 f"this one has {len(pzones)}")
        name, z = next(iter(pzones.items()))
        if not z.get("space"):
            raise CombineRefused(f"{r['dir']}: zone {name} has no known size; it cannot be "
                                 f"weighted")
        fpc, fpc_notes = fault_populations(population)
        counts = samp.get("counts") or {}
        valid = int(samp.get("valid") or 0)
        x = valid - counts.get("masked", 0) if outcome == "failure" else int(counts.get(outcome, 0))
        key = (name, z.get("what"), z["space"],
               json.dumps(z.get("pinned"), sort_keys=True, default=str))
        m = atoms.get(key)
        same = [a for k, a in atoms.items() if k[:3] == key[:3]]
        if same and (any(a["legacy"] for a in same) or "pinned" not in z):
            m = same[0]
            raise CombineRefused(
                f"cannot combine: {m['dirs'][0]} and {r['dir']} both report zone {name} "
                f"({z.get('what')}, {z['space']} faults), and at least one was recorded "
                f"before a zone named its pinned harts, memory slice, cache set and way, so "
                f"they may be one zone or two disjoint ones. Combine campaigns of one zone "
                f"recorded by this version, or leave one of them out")
        if m is None:
            label = name
            used = {a["zone"] for a in atoms.values()}
            if label in used and z.get("what"):
                label = f"{name} ({z.get('what')})"
            k = 2
            while label in used:
                label = f"{name} #{k}"
                k += 1
            m = atoms[key] = {"zone": label, "source_zone": name, "dirs": [],
                              "space": z["space"], "n": 0, "successes": 0,
                              "fault_population": fpc[name], "legacy": "pinned" not in z}
            notes.extend(n for n in fpc_notes if n not in notes)
        elif m["fault_population"] or fpc[name]:
            # Two separate draws without replacement can repeat a fault.
            m["fault_population"] = None
            notes.append(f"zone {name} combines several campaigns drawn separately, so "
                         f"its variance has no finite population correction")
        m["dirs"].append(r["dir"])
        m["n"] += valid
        m["successes"] += x
    strata = [Stratum(m["zone"], m["space"], m["successes"], m["n"], m["fault_population"])
              for m in atoms.values()]
    est = stratified_estimate(strata, confidence, method)
    injection_weighted = interval(sum(s.successes for s in strata),
                                  sum(s.n for s in strata), confidence, method)
    # A group is a subtotal over its zones, weighted by size within the
    # group. It is reported beside the total and never replaces its strata.
    by_group: Dict[str, List[Stratum]] = {}
    for m, st in zip(atoms.values(), strata):
        g = (groups or {}).get(m["source_zone"])
        if g is not None:
            m["group"] = g
            by_group.setdefault(g, []).append(st)
    group_out: Dict[str, Any] = {}
    for g, members in by_group.items():
        sub = stratified_estimate(members, confidence, method).as_dict()
        sub["zones"] = [st.name for st in members]
        sub["weight_in_total"] = sum(est.weights[st.name] for st in members)
        group_out[g] = sub
    zones_out = [{k: v for k, v in m.items() if k not in ("source_zone", "legacy")}
                 for m in atoms.values()]
    out = {"outcome": outcome, "zones": zones_out,
           "weighted": est.as_dict(),
           "injection_weighted": injection_weighted.as_dict(),
           "identity": ids[0], "notes": notes}
    if group_out:
        out["groups"] = group_out
    if allocate:
        if margin is None:
            raise CombineRefused("--allocate needs --margin")
        pops = [s.population for s in strata]
        ps = [s.successes / s.n if s.n else 0.5 for s in strata]
        mode = "neyman" if allocate == "neyman" else "proportional"
        n = stratified_sample_size(margin, pops, ps, confidence, mode, finite_population=False)
        alloc = (neyman_allocation(n, pops, ps) if mode == "neyman"
                 else proportional_allocation(n, pops))
        out["allocation"] = {"method": mode, "margin": margin, "total": n,
                             "per_zone": {s.name: a for s, a in zip(strata, alloc)},
                             "pilot": {s.name: p for s, p in zip(strata, ps)}}
    return out
