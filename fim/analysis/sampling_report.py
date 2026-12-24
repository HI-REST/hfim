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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fim.analysis.sampling import (SILICON, Stratum, interval, leveugle_sample_size,
                                   neyman_allocation, outcome_counts,
                                   proportional_allocation, rule_of_three,
                                   stratified_estimate, stratified_sample_size)

from fim.analysis.classifier import REPORT_OUTCOME_ORDER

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

def _breakpoint_instants(campaign: Any, plan: Any) -> Dict[str, Any]:
    """The instants of a breakpoint draw, a (PC, hit) pair, by the rules of
    InjectionPointSelector.select_address and FaultlistBuilder.generate: the
    PC is drawn weighted by the hits the golden counted, then one of its
    hits uniformly, so every counted execution has the same probability
    (hits / total x 1 / hits). A point named in the configuration, or the
    fim_breakpoint marker when it ran, is the only PC."""
    hits = getattr(campaign, "window_hits", None) or {}
    symbol_address = getattr(getattr(campaign, "elf_parser", None), "get_symbol_address", None)

    def address_of(symbol: Any) -> Optional[int]:
        try:
            return int(symbol_address(symbol))
        except Exception:   # no ELF here, or no such symbol
            return None

    def one_point(pc: int, what: str) -> Dict[str, Any]:
        # A PC the golden did not count fires on its first hit.
        n = max(1, int(hits.get(pc) or 0))
        return {"count": n, "how": f"breakpoint: one fixed address 0x{pc:x} ({what}), "
                                   f"uniform over its {n} hit(s) in the golden"}

    if plan.inject_at_symbol or plan.inject_at_addr is not None:
        base = (address_of(plan.inject_at_symbol) if plan.inject_at_symbol
                else int(str(plan.inject_at_addr), 0))
        if base is None:
            return {"count": None, "how": f"breakpoint: one fixed address "
                                          f"({plan.inject_at_symbol}), not resolved"}
        return one_point(base + int(str(plan.inject_at_offset or 0), 0),
                         "inject_at_symbol" if plan.inject_at_symbol else "inject_at_addr")
    marker = address_of("fim_breakpoint")
    if marker is not None and marker in hits:
        return one_point(marker, "the fim_breakpoint marker")
    if hits:
        excluded = (campaign._get_point_selector().pc_exclusions()
                    if plan.injection_pc_exclude else [])
        kept = [n for pc, n in hits.items()
                if not any(lo <= pc <= hi for lo, hi in excluded)]
        return {"count": sum(kept) or None,
                "how": f"breakpoint: uniform over the {sum(kept)} instruction executions the "
                       f"golden counted in the window (a PC weighted by its hits, then one "
                       f"of them)"}
    return {"count": None,
            "how": "breakpoint: the golden has no hit counts, so a static address of the "
                   "window uniformly, at its first hit; the estimate is per static address, "
                   "not per executed instruction"}


def _drawn_harts(config: Mapping[str, Any], num_cores: int) -> int:
    """How many harts the faultlist draws from: the ones target_core names."""
    from fim.utils.board import core_candidates
    try:
        return len(set(core_candidates(config)))
    except ValueError:      # the faultlist refuses this campaign, with the reason
        return num_cores


def _cluster_harts(config: Mapping[str, Any], num_cores: int) -> int:
    """How many slices memory_per_core splits its target into: every hart of
    the cluster, as FaultlistBuilder._memory_slice_count counts them."""
    from dataclasses import replace
    from fim.utils.board_view import board_settings
    return _drawn_harts(replace(board_settings(config), target_core=None), num_cores)


def _instants(campaign: Any, plan: Any, backend: str = "qemu") -> Dict[str, Any]:
    """How many instants the injection point is drawn from, and how."""
    mode = plan.injection_mode
    if mode == "breakpoint":
        return _breakpoint_instants(campaign, plan)
    # A named address fixes the instant of a probe's pc trigger only: in every
    # other case the draw is over the instruction count and never reads it.
    if backend == "hardware" and (plan.inject_at_addr is not None
                                  or plan.inject_at_symbol is not None):
        return {"count": 1, "how": "one fixed instant (inject_at_addr / inject_at_symbol)"}
    lo = int(getattr(campaign, "fim_init_icount", 0) or 0)
    hi = int(getattr(campaign, "total_instructions", 0) or 0)
    if mode != "icount":
        if plan.min_instructions:
            lo = int(plan.min_instructions)
        if plan.max_instructions is not None:
            hi = int(plan.max_instructions)
    if hi > lo:
        return {"count": hi - lo + 1, "how": f"{mode}: instruction count uniform in [{lo}, {hi}]"}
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


def campaign_population(campaign: Any, config: Mapping[str, Any]) -> Dict[str, Any]:
    """{zones: {name: {sites, bits_per_site, faults_per_site, space,
    population}}, instants, notes}. population = space x instants when
    both are known (Leveugle's N), else None."""
    from fim.campaigns.fault_plan import fault_plan
    plan = fault_plan(config)
    targets = plan.target_types if isinstance(plan.target_types, list) else [plan.target_types]
    target = plan.fault_target or (targets[0] if targets else None)
    from fim.campaigns.campaign_view import campaign_spec
    instants = _instants(campaign, plan, campaign_spec(config).backend)
    k = max(1, int(plan.multi_bit_count or 1))
    zones: Dict[str, Dict[str, Any]] = {}
    notes: List[str] = []
    harts = 1
    if plan.num_cores > 1 and target != "memory":
        harts = _drawn_harts(config, plan.num_cores)
        notes.append(f"the hart is drawn among {harts}; every hart's copy of the target is a site")

    if target == "register":
        regs = list(getattr(campaign, "_target_registers", None) or plan.target_registers or [])
        width = _bit_width(campaign, plan, "register", 64)
        zones["registers"] = {"sites": len(regs) * harts, "bits_per_site": width,
                              "what": ", ".join(regs)}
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
            sites = max(0, (a1 - a0) // access)
            if plan.memory_per_core and plan.num_cores > 1:
                # One equal slice per hart; the draw stays in the slices of
                # the harts target_core names.
                slices = _cluster_harts(config, plan.num_cores)
                drawn = _drawn_harts(config, plan.num_cores)
                sites = sites // slices * drawn
                notes.append(f"memory_per_core: {drawn} of {slices} slices can be hit")
            zones[str(name)] = {"sites": sites, "bits_per_site": width,
                                "what": f"0x{start:x}..0x{end:x}, {access}-byte words"}
            if plan.section == ".stack-live":
                notes.append(".stack-live: the size is the deepest stack the golden saw; "
                             "at an instant only the live part of it can be hit")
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
            zones[f"cache_{level}"] = {
                "sites": sets * ways * geom["line_size"] * harts, "bits_per_site": width,
                "what": f"{sets} sets x {ways} ways x {geom['line_size']} bytes"}
        lines = plan.cache_lines or "valid"
        if lines == "valid" and not (plan.cache_set is not None or plan.cache_way is not None):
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
    if k > 1:
        notes.append(f"multi_bit_count={k}: a fault is a set of {k} distinct bits of one "
                     f"site, so a site holds C(bits, {k}) faults")
    if plan.injection_pc_exclude:
        notes.append("injection_pc_exclude removes PCs from the breakpoint draw; the "
                     "population excludes them")
    return {"zones": zones, "instants": instants, "notes": notes,
            "with_replacement": bool(plan.sampling_with_replacement)}


def stratum_sizes(zones: Mapping[str, Mapping[str, Any]],
                  with_replacement: bool) -> Tuple[Dict[str, Any], bool]:
    """({zone: size}, finite_population) for stratified_estimate.

    A draw without replacement does not repeat a complete fault, which has
    an instant, so the sampling fraction is n_h over bits x instants
    (`population`), never over bits (`space`). Every zone shares the
    instants, so both give the same weights. With replacement, or when a
    population is not known, the bits weight the zones and there is no
    finite population correction."""
    populations = {n: z.get("population") for n, z in zones.items()}
    if not with_replacement and populations and all(populations.values()):
        return populations, True
    return {n: z.get("space") for n, z in zones.items()}, False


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
    pops = [z.get("population") for z in zones.values()]
    with_repl = population.get("with_replacement", True)
    if not with_repl and len(zones) == 1 and pops[0]:
        report["leveugle_n_p05_finite"] = leveugle_sample_size(
            rule["margin"], conf, 0.5, population=int(pops[0]))
    notes = list(population.get("notes") or [])
    if len(zones) > 1:
        names = list(zones)
        sizes, finite = stratum_sizes(zones, with_repl)
        if rule["strata"] == "by_size" and all(sizes.values()):
            report["stratified"] = {}
            for o in _reported(counts, rule["outcome"]):
                strata = []
                for n in names:
                    sub = [out for out, z in zip(outcomes, zone_of_rows)
                           if zone_name(z, names) == n]
                    c, v, _ = outcome_counts(sub)
                    x = v - c["masked"] if o == "failure" else c[o]
                    strata.append(Stratum(n, sizes[n], x, v))
                report["stratified"][o] = stratified_estimate(
                    strata, conf, method, finite_population=finite).as_dict()
            notes.append("zones weighted by size in bits (strata: by_size); the totals "
                         "under `stratified` are the population estimates")
            # The same for every outcome: they come from the zones' valid rows.
            notes += report["stratified"]["failure"]["notes"]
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


def _planning_rate(s: Stratum, confidence: float) -> float:
    """The rate --allocate plans zone `s` with. A pilot that saw no event, or
    only events, has no variance to plan from, and 0 would give the zone no
    injections: its rule-of-three bound is used instead, at most 0.5 (the
    most injections), which is also the rate of a zone with no pilot."""
    if s.n == 0:
        return 0.5
    if 0 < s.successes < s.n:
        return s.successes / s.n
    bound = min(rule_of_three(s.n, confidence), 0.5)
    return bound if s.successes == 0 else 1.0 - bound


def combine(run_dirs: Sequence[str], outcome: str = "sdc", confidence: float = 0.95,
            method: str = "wilson", groups: Optional[Mapping[str, str]] = None,
            allocate: Optional[str] = None, margin: Optional[float] = None) -> Dict[str, Any]:
    """Weighted total of separate campaigns, one zone each, by zone size.

    Refuses unless every campaign has the same binary hash, golden, fault
    model, backend, multi_bit_count and injection window: only then are the
    zones strata of one population and their sizes comparable weights.
    Zones that overlap (.data and a variable in it) are not checked.
    `groups` maps a zone name to a report group (.data and .bss as "data"):
    `zones` then has one row per group, with its own size-weighted subtotal
    (`weighted`). The total does not change, and neither does `allocate`,
    whose injections are per zone, since a follow-up campaign has one zone.

    Campaigns that drew from the same zone (the same bits, not only the same
    name) with different seeds are one stratum: their injections are pooled
    and the zone's size counts once. The same zone with the same seed is the
    same sample twice, and is refused. `allocate` (proportional or neyman) with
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
            raise CombineRefused(
                f"cannot combine: the campaigns differ in {key} "
                f"({sorted(values)}). Zones are strata of one population only with the "
                f"same binary, golden, fault model, backend and injection window")
    by_zone: Dict[str, Dict[str, Any]] = {}
    keys: Dict[str, str] = {}       # what the zone is -> its name in by_zone
    for r in runs:
        samp = r["record"]
        pop = samp.get("population") or {}
        pzones = pop.get("zones") or {}
        if len(pzones) != 1:
            raise CombineRefused(f"{r['dir']}: combine takes campaigns of one zone each; "
                                 f"this one has {len(pzones)}")
        name, z = next(iter(pzones.items()))
        if not z.get("space"):
            raise CombineRefused(f"{r['dir']}: zone {name} has no known size; it cannot be "
                                 f"weighted")
        counts = samp.get("counts") or {}
        valid = int(samp.get("valid") or 0)
        x = valid - counts.get("masked", 0) if outcome == "failure" else int(counts.get(outcome, 0))
        # Two campaigns repeat a zone when they drew from the same bits. The
        # name does not say it: every register campaign is `registers`.
        key = json.dumps([name, z.get("what"), z["space"], pop.get("notes")], default=str)
        if key not in keys:
            keys[key] = f"{name} [{r['dir']}]" if name in by_zone else name
            by_zone[keys[key]] = {"zone": keys[key], "group": (groups or {}).get(name, keys[key]),
                                  "dirs": [], "seeds": [], "space": z["space"],
                                  "population": z.get("population"), "n": 0, "successes": 0}
        m = by_zone[keys[key]]
        seed = r["meta"].get("seed")
        if seed is not None and seed in m["seeds"] or \
                os.path.realpath(r["dir"]) in map(os.path.realpath, m["dirs"]):
            raise CombineRefused(
                f"cannot combine: {r['dir']} repeats zone {name} with the seed of another "
                f"campaign ({seed}), so it drew the same faults and adds no information. "
                f"Leave one out, or run it again with another seed")
        m["dirs"].append(r["dir"])
        m["seeds"].append(seed)
        m["n"] += valid
        m["successes"] += x
    # The correction needs every campaign drawn without replacement, and one
    # draw per zone: two draws can repeat each other's faults.
    with_repl = len(by_zone) < len(runs) or any(
        (r["record"].get("population") or {}).get("with_replacement", True) for r in runs)
    sizes, finite = stratum_sizes(by_zone, with_repl)
    strata = [Stratum(name, sizes[name], m["successes"], m["n"])
              for name, m in by_zone.items()]
    est = stratified_estimate(strata, confidence, method, finite_population=finite)
    injection_weighted = interval(sum(s.successes for s in strata),
                                  sum(s.n for s in strata), confidence, method)
    # The report rows: one per group. The total above never sees them.
    rows: Dict[str, Dict[str, Any]] = {}
    for s, m in zip(strata, by_zone.values()):
        row = rows.setdefault(m["group"], {"zone": m["group"], "dirs": [], "space": 0,
                                           "n": 0, "successes": 0, "weight": 0.0,
                                           "members": []})
        row["dirs"] += m["dirs"]
        row["members"].append(s.name)
        row["weight"] += est.weights[s.name]
        for k in ("space", "n", "successes"):
            row[k] += m[k]
    for row in rows.values():
        if len(row["members"]) > 1:
            row["weighted"] = stratified_estimate(
                [s for s in strata if s.name in row["members"]], confidence, method,
                finite_population=finite).as_dict()
    out = {"outcome": outcome, "zones": list(rows.values()),
           "weighted": est.as_dict(),
           "injection_weighted": injection_weighted.as_dict(),
           "identity": ids[0]}
    if allocate:
        if margin is None:
            raise CombineRefused("--allocate needs --margin")
        pops = [s.population for s in strata]
        ps = [_planning_rate(s, confidence) for s in strata]
        mode = "neyman" if allocate == "neyman" else "proportional"
        n = stratified_sample_size(margin, pops, ps, confidence, mode, finite_population=False)
        alloc = (neyman_allocation(n, pops, ps) if mode == "neyman"
                 else proportional_allocation(n, pops))
        out["allocation"] = {"method": mode, "margin": margin, "total": n,
                             "per_zone": {s.name: a for s, a in zip(strata, alloc)},
                             "pilot": {s.name: p for s, p in zip(strata, ps)}}
    return out
