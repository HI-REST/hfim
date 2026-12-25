# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""m5out → InjectionResult producers.

Parse gem5 output files and populate the
corresponding columns on an InjectionResult instance.

Each producer is a pure function: takes a path to an m5out directory and
returns a dict of values to assign onto an InjectionResult. The orchestrator
`populate_result_from_m5out()` dispatches to whichever producers are relevant
based on the campaign's `mem_backend` and `fault_target` settings.

Producers MUST be tolerant of missing or partial files - gem5 doesn't emit
every artifact every run. A producer that finds no input returns an empty
dict, never raises. Callers decide what to do with the gap (e.g., warn).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Any, Dict, Optional

from fim.analysis.observable_state import load_state_json

logger = logging.getLogger(__name__)


# ── Cache injection coordinates ────────────────────────────────


# The target the injector writes in its report: cache[set=S,way=W,off=B] with
# an optional ",valid=K/N" or ",invalid", cache_tag[set=S,way=W],
# cache_tag_shadow[set=S,way=W] and coherence[set=S,way=W].<bit>.
_REPORT_CELL_RE = re.compile(
    r"^(?P<array>cache|cache_tag|cache_tag_shadow|coherence)"
    r"\[set=(?P<set>\d+),way=(?P<way>\d+)(?:,off=(?P<off>\d+))?")


def parse_cache_injection_report(m5out_dir: str) -> Dict[str, Any]:
    """The cache cell gem5 hit, from the injector's injection_report.json:
    set and way, block_offset for a fault in the data or its check bits, and
    cache_level for the tag and coherence faults, which are always in the
    L1D (a data fault's level is the row's own target). {} when there is no
    report or it names no cache cell."""
    path = Path(m5out_dir) / "injection_report.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.warning("injection_report.json malformed at %s: %s", path, exc)
        return {}
    cell = _REPORT_CELL_RE.match(str(data.get("target") or "")) if isinstance(data, dict) else None
    if cell is None:
        return {}
    out: Dict[str, Any] = {"set": int(cell["set"]), "way": int(cell["way"])}
    if cell["off"] is not None:
        out["block_offset"] = int(cell["off"])
    if cell["array"] != "cache":
        out["cache_level"] = "l1d"
    return out


# ── DRAMsim3 per-access energy ─────────────────────────────────


# ── Cache ECC shadow-map outcome ──────────────────────────────


_FIMECC_DECODE_RE = re.compile(
    r"FIM-ECC (?P<verdict>corrected|detected|silent|ecc_off|"
    r"parity_detected|parity_silent) "
    r"bits=(?P<bits>\d+)"
)
_FIMECC_LATENT_RE = re.compile(
    r"FIM-ECC latent_(?P<dirty>clean|dirty) "
)
# Check-bit verdict lines from BaseCache::applyFimEccDecode.
# false_correct/false_due/checkbit_silent (SECDED) and
# parity_check_false_due (parity) fire when ECC is enabled AND the
# registered fault was tagged is_check_bit=true. mask: the check bits
# that flipped, on the lines that name them.
_FIMECC_CHECKBIT_RE = re.compile(
    r"FIM-ECC (?P<verdict>false_correct|false_due|checkbit_silent|"
    r"ecc_off_checkbit|parity_check_false_due)"
    r"(?: offset=\d+ (?:check_)?mask=(?P<mask>0x[0-9a-fA-F]+))?"
)
# The verdicts of a read the ECC cannot correct: it answers with an error.
CACHE_ECC_DETECTIONS = frozenset({
    "detected", "false_due", "parity_detected", "parity_check_false_due"})
# Tag-array parity verdicts from BaseTags::findBlock and
# the end-of-sim drain.
_FIMTAG_RE = re.compile(
    r"FIM-TAG (?P<verdict>false_miss|false_hit|latent|"
    r"latent_unconsumed|registered)"
)


def parse_cache_ecc_verdict(injection_outdir: str) -> Dict[str, Any]:
    """Cache ECC verdict producer.

    Parses `gem5_stderr.log` in this injection's output directory for
    FIM-ECC verdict markers emitted by `BaseCache::applyFimEccDecode`
    and `BaseCache::handleFimEccEviction`. Returns dict suitable for
    _apply() onto an InjectionResult:

      - cache_ecc_engaged: True iff applyFimEccDecode ran at least once
        for this injection. False iff a fault was registered and never
        consumed (the line was evicted before being read).
      - cache_evicted_unread: True iff handleFimEccEviction emitted a
        latent_clean / latent_dirty marker.
      - cache_ecc_corrected: True iff the SECDED oracle corrected at
        least one read (bits==1 + ECC enabled).
      - cache_ecc_detected_bits: max bits flipped in any decode for
        this injection. Diagnostic only: two bits that parity missed
        count here too.
      - cache_ecc_detected: True iff a read hit an error the ECC cannot
        correct (CACHE_ECC_DETECTIONS).
      - outcome_override: when set, the campaign loop should adopt
        this outcome class for the row (LATENT_CLEAN / LATENT_DIRTY /
        DETECTED). None = leave classifier's verdict alone.

    Returns {} if the stderr log is absent.
    """
    stderr_path = Path(injection_outdir) / "gem5_stderr.log"
    if not stderr_path.is_file():
        return {}
    try:
        text = stderr_path.read_text(errors="replace")
    except OSError:
        return {}

    decodes = list(_FIMECC_DECODE_RE.finditer(text))
    latents = list(_FIMECC_LATENT_RE.finditer(text))
    checkbits = list(_FIMECC_CHECKBIT_RE.finditer(text))

    if not decodes and not latents and not checkbits:
        # No FIM-ECC marker at all - either the injection didn't run,
        # or this is a non-cache injection. Leave the columns blank.
        return {}

    out: Dict[str, Any] = {}
    out["cache_ecc_engaged"] = bool(decodes) or bool(checkbits)
    out["cache_evicted_unread"] = bool(latents)
    # Dirty/clean preservation: classify_batch later
    # overwrites result.outcome from UART/state, dropping the
    # latent_dirty signal the producer sets below. Snapshot the
    # dirty-at-eviction signal in its own attribute so the
    # override_outcome_for_cache_ecc hook can recover it after
    # classify_batch has run. Silicon-faithful: a dirty eviction
    # ships corrupted bytes to L2/DRAM (latent_dirty), a clean
    # eviction discards them (latent_clean) - the two outcomes
    # are NOT interchangeable.
    if latents:
        out["cache_evicted_dirty"] = any(
            m.group("dirty") == "dirty" for m in latents
        )

    corrected = False
    max_bits = 0
    for m in decodes:
        verdict = m.group("verdict")
        try:
            bits = int(m.group("bits"))
        except (TypeError, ValueError):
            bits = 0
        if verdict == "corrected":
            corrected = True
        if bits > max_bits:
            max_bits = bits
    for m in checkbits:
        if m.group("verdict") in CACHE_ECC_DETECTIONS and m.group("mask"):
            max_bits = max(max_bits, bin(int(m.group("mask"), 16)).count("1"))
    if decodes or checkbits:
        out["cache_ecc_corrected"] = corrected
        out["cache_ecc_detected_bits"] = max_bits

    # Surface false-correct flag for downstream analysis.
    has_false_correct = any(
        m.group("verdict") == "false_correct" for m in checkbits
    )
    detected = any(m.group("verdict") in CACHE_ECC_DETECTIONS
                   for m in decodes + checkbits)
    # Kept apart from the outcome, which classify_batch rewrites: the
    # override_outcome_for_cache_ecc hook reads it afterwards.
    out["cache_ecc_detected"] = detected
    if checkbits:
        out["ecc_false_correct"] = has_false_correct

    # Outcome reclassification from the ECC verdicts.
    if detected:
        # An error the ECC saw and could not correct, whatever the
        # program did afterwards.
        out["outcome"] = "detected"
    elif latents:
        # If multiple markers exist (shouldn't, one record per blkAddr),
        # prefer dirty over clean since dirty propagates corruption
        # downstream.
        dirty = any(m.group("dirty") == "dirty" for m in latents)
        out["outcome"] = "latent_dirty" if dirty else "latent_clean"
    elif has_false_correct:
        # Check-bit fault produced a miscorrection. The
        # data bit was clean but the decoder flipped it; workload
        # may see SDC. Distinct from genuine 3+ bit SDC because the
        # ECC ITSELF caused the corruption.
        out["outcome"] = "ecc_false_correct"
    # corrected, silent, parity_silent and ecc_off leave the outcome to the
    # classifier: the program read a right value, or a wrong one no one saw.

    return out


_FIMDRAMECC_RE = re.compile(
    r"FIM-DRAM-ECC (?P<verdict>corrected|detected|silent) bits=\d+")


def parse_dram_ecc_verdict(injection_outdir: str) -> Dict[str, Any]:
    """DRAM ECC producer (hfim-sim-gem5 >= 23.9.0): one FIM-DRAM-ECC line
    in gem5_stderr.log per 64-bit word the fault changed.

    Sets dram_ecc_detected (a word with 2 wrong bits, which the controller
    flags when it is read) and dram_ecc_silent (a word with 3 or more,
    which it does not). gem5 does not say whether the program read the
    word, so no outcome follows here: override_outcome_for_dram_ecc reads
    these next to the classified one. {} without such a line."""
    try:
        text = (Path(injection_outdir) / "gem5_stderr.log").read_text(errors="replace")
    except OSError:
        return {}
    verdicts = {m.group("verdict") for m in _FIMDRAMECC_RE.finditer(text)}
    if not verdicts:
        return {}
    return {"dram_ecc_detected": "detected" in verdicts,
            "dram_ecc_silent": "silent" in verdicts}


def parse_tag_parity_verdict(injection_outdir: str) -> Dict[str, Any]:
    """Tag parity producer. Parses FIM-TAG verdict markers from
    gem5_stderr.log to populate tag-fault columns and override the
    outcome class to tag_false_miss / tag_false_hit / tag_latent.
    Returns {} when no FIM-TAG markers are present (non-tag-injection
    campaign).
    """
    stderr_path = Path(injection_outdir) / "gem5_stderr.log"
    if not stderr_path.is_file():
        return {}
    try:
        text = stderr_path.read_text(errors="replace")
    except OSError:
        return {}

    matches = list(_FIMTAG_RE.finditer(text))
    if not matches:
        return {}

    verdicts = {m.group("verdict") for m in matches}
    out: Dict[str, Any] = {"tag_fault_engaged": True}

    # Outcome reclassification: silent SDC wins over miss wins over
    # latent (most-pessimistic semantics).
    if "false_hit" in verdicts:
        out["outcome"] = "tag_false_hit"
    elif "false_miss" in verdicts:
        out["outcome"] = "tag_false_miss"
    elif "latent" in verdicts or "latent_unconsumed" in verdicts:
        out["outcome"] = "tag_latent"
    # "registered" alone (no verdict) means the fault was installed
    # but the cache state changed before any lookup hit the corrupted
    # entry. Same as latent for outcome purposes; only emit if
    # neither false_* nor latent fired.
    if "outcome" not in out and "registered" in verdicts:
        out["outcome"] = "tag_latent"

    # Snapshot the producer verdict in a non-outcome attribute so the
    # override_outcome_for_tag_parity hook can restore it after
    # classify_batch overwrites result.outcome from UART/state. Without
    # this snapshot, a tag_false_hit (silent SDC: wrong-line data
    # served as a hit) silently demotes to tag_latent (fault never
    # observed) - a real SDC is lost in the accounting.
    if "outcome" in out:
        out["tag_verdict_snapshot"] = out["outcome"]

    return out


def parse_dramsim3_json(m5out_dir: str) -> Dict[str, Any]:
    """DRAMsim3 energy producer.

    Reads `m5out/dramsim3.json` and returns total energy summed across all
    channels, converted from picojoules to joules. Returns {} if absent.

    Schema reference: senior's sample dramsim3.json - top-level keys are
    string channel IDs ("0", "1", ...). Each channel has a `total_energy`
    field in pJ.
    """
    path = Path(m5out_dir) / "dramsim3.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        logger.warning("dramsim3.json malformed at %s: %s", path, exc)
        return {}

    total_pj = 0.0
    for channel_id, ch in data.items():
        if not isinstance(ch, dict):
            continue
        # total_energy may be missing on degenerate runs; skip silently
        e = ch.get("total_energy")
        if isinstance(e, (int, float)):
            total_pj += float(e)

    if total_pj <= 0:
        return {}
    return {"dram_energy_J": total_pj * 1e-12}


# ── McPAT power / area ─────────────────────────────────────────


# Regexes for parsing McPAT's stdout. Actual McPAT 0.8 format is hierarchical
# indented blocks where each component has "Area = X mm^2", "Peak Dynamic
# Power = X W", "Subthreshold Leakage Power = X W", "Runtime Dynamic Power
# = X W". The first System block is the total; the first "Core 0:" block
# is core. L1D/L2 are nested under Core.
# Use Runtime Dynamic Power as the headline number since it reflects the
# actual workload's energy, not the theoretical peak.
_RE_TOTAL_POWER = re.compile(
    r"System:.*?Runtime\s+Dynamic\s+Power\s*=\s*([0-9.eE+-]+)\s*W",
    re.IGNORECASE | re.DOTALL,
)
_RE_AREA = re.compile(
    r"System:.*?Area\s*=\s*([0-9.eE+-]+)\s*mm\^2",
    re.IGNORECASE | re.DOTALL,
)
_RE_CORE_POWER = re.compile(
    r"Core 0:.*?Runtime\s+Dynamic\s+Power\s*=\s*([0-9.eE+-]+)\s*W",
    re.IGNORECASE | re.DOTALL,
)
_RE_L1D = re.compile(
    r"Data Cache:.*?Runtime\s+Dynamic\s+Power\s*=\s*([0-9.eE+-]+)\s*W",
    re.IGNORECASE | re.DOTALL,
)
_RE_L2 = re.compile(
    # Tolerant of leading whitespace - real McPAT 0.8 output indents
    # L2: under the System section.
    r"^[ \t]*L2(?: Cache)?[ \t]*:[ \t]*\n(?:[ \t]+[^\n:=]+=[^\n]*\n)*?"
    r"[ \t]+Runtime\s+Dynamic\s+Power\s*=\s*([0-9.eE+-]+)\s*W",
    re.IGNORECASE | re.MULTILINE,
)


def run_mcpat(
    m5out_dir: str,
    template_xml: str,
    mcpat_binary: str = "mcpat",
    translator: str = "scripts/gem5_to_mcpat.py",
) -> Dict[str, Any]:
    """McPAT power / area producer.

    Runs the gem5 → McPAT pipeline:
      1. `gem5_to_mcpat.py -c config.json -s stats.txt -t template.xml -o mcpat-in.xml`
      2. `mcpat -infile mcpat-in.xml` (capture stdout)
      3. Parse for Total Power, Core Power, L1D/L2 Power, Total Area.

    Returns {} if any step fails. Each parser is best-effort - partial
    coverage yields a partial dict, never raises.
    """
    m5 = Path(m5out_dir)
    config_json = m5 / "config.json"
    stats_txt = m5 / "stats.txt"
    if not (config_json.exists() and stats_txt.exists()):
        return {}

    if translator == "scripts/gem5_to_mcpat.py" and not Path(translator).is_file():
        checkout_script = Path(__file__).resolve().parents[2] / translator
        installed_script = Path(sysconfig.get_path("data")) / "share/hfim/gem5_to_mcpat.py"
        translator = str(checkout_script if checkout_script.is_file() else installed_script)
    template = Path(template_xml)
    if template.parent == Path("fim/configs/mcpat") and not template.is_file():
        template_xml = str(Path(__file__).resolve().parents[1] / "configs/mcpat" / template.name)
    mcpat_in = m5 / "mcpat-in.xml"
    try:
        subprocess.run(
            [
                sys.executable, translator,
                "-c", str(config_json), "-s", str(stats_txt),
                "-t", template_xml, "-o", str(mcpat_in),
            ],
            check=True, capture_output=True, text=True, timeout=120,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError) as exc:
        logger.warning("McPAT translator failed: %s", exc)
        return {}

    if not mcpat_in.exists() or mcpat_in.stat().st_size == 0:
        return {}

    try:
        r = subprocess.run(
            [mcpat_binary, "-infile", str(mcpat_in)],
            check=True, capture_output=True, text=True, timeout=120,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError) as exc:
        logger.warning("McPAT binary failed: %s", exc)
        return {}

    parsed = _parse_mcpat_stdout(r.stdout)
    # Provenance label travels with the parsed values.
    # Also emit power_model_note + total_power_W_silicon_typ
    # so the methodology gap is visible row-by-row, not just in the
    # template header file.
    if parsed:
        model = _infer_power_model(template_xml)
        parsed["power_model"] = model
        note, sil_typ = _power_model_metadata(model)
        if note:
            parsed["power_model_note"] = note
        if sil_typ is not None:
            parsed["total_power_W_silicon_typ"] = sil_typ
    return parsed


# power_model enum. Source of truth is an explicit
# "power_model: <enum>" key inside the McPAT template's header comment.
# The generic template is labelled 'mcpat_generic_ooo_reference' (it
# inherits verbatim from nv-gem5/ext/mcpat/regression/test-0/
# power_region0.xml). A calibrated template sets its own header marker
# (e.g. 'mcpat_c906_calibrated') and the column follows it.
_POWER_MODEL_KEY_RE = re.compile(
    r"power_model:\s*([a-zA-Z0-9_]+)"
)
_POWER_MODEL_DEFAULT = "mcpat_generic_ooo_reference"


def _infer_power_model(template_xml: str) -> str:
    """Read the McPAT template header for a 'power_model: <enum>' marker.

    Default 'mcpat_generic_ooo_reference' is the safe fallback - any
    uncalibrated template (or one missing the marker entirely) resolves
    there, so an unlabelled template never silently claims calibration.
    """
    try:
        head = open(template_xml, "rb").read(4096).decode("utf-8", "replace")
    except OSError:
        return _POWER_MODEL_DEFAULT
    m = _POWER_MODEL_KEY_RE.search(head)
    if m:
        return m.group(1)
    return _POWER_MODEL_DEFAULT


# Per-enum metadata travels with the row.
#
# (note, total_power_W_silicon_typ) per power_model value:
#   - note: free-text describing the known systematic bias of the
#     active model. Empty string when no bias is known.
#   - total_power_W_silicon_typ: BL808 / class-analogue datasheet
#     typical for fibonacci-class workloads at the calibrated clock,
#     in W. None when no silicon reference exists (e.g. the Xeon
#     reference template - no C906 silicon claim made).
#
# BL808 typ: T-Head C906 sub-cluster at 480 MHz / 28nm = ~80-150 mW
# (datasheet+ARM A53 analogue band). We pin the upper end (150 mW)
# as the conservative typ that lets relative-delta still show
# percentage-scale differences without saturating the column.
#
# The 14x under-estimation factor for McPAT 0.8 in-order on C906
# is documented inline; the published source is Alejandro
# Serrano-Cases et al., Microprocessors and Microsystems 2022, which
# measured gem5/McPAT systematic 2-5x under-estimation against beam.
# Our raw measurement (0.0105 W) vs 0.150 W silicon-typ = 14.3x;
# this is at the high end of the MicMicro 2022 range, consistent
# with C906's small, single-issue, low-leakage profile being a
# harder case for McPAT than the Xeon/A57 cores in their study.
_POWER_MODEL_METADATA = {
    "mcpat_generic_ooo_40nm_reference": (
        "uncalibrated_gem5_mcpat_40nm_ooo_reference", None,
    ),
    "mcpat_pi5_cpu_l2_22nm_proxy": (
        "uncalibrated_22nm_cpu_and_private_cache_estimate_excludes_shared_L3_and_board", None,
    ),
    "mcpat_c906_inorder": (
        "mcpat08_inorder_underestimates_~14x_vs_bl808_silicon_typ"
        " (alejandro_micmicro2022)",
        0.150,
    ),
    "mcpat_c906_calibrated": (
        "mcpat08_ooo_overestimates_~1.04x_silicon_inflated_by_phantom_ooo_logic",
        0.150,
    ),
    "mcpat_generic_ooo_reference": (
        "xeon_reference_template_no_c906_silicon_claim",
        None,
    ),
}


def _power_model_metadata(model: str):
    return _POWER_MODEL_METADATA.get(model, ("", None))


def _parse_mcpat_stdout(text: str) -> Dict[str, Any]:
    """Pull power/area from McPAT's stdout dump. Internal - exposed for tests."""
    out: Dict[str, Any] = {}
    m = _RE_TOTAL_POWER.search(text)
    if m:
        out["total_power_W"] = float(m.group(1))
    m = _RE_AREA.search(text)
    if m:
        out["total_area_mm2"] = float(m.group(1))
    m = _RE_CORE_POWER.search(text)
    if m:
        out["core_power_W"] = float(m.group(1))
    m = _RE_L1D.search(text)
    if m:
        out["l1d_power_W"] = float(m.group(1))
    m = _RE_L2.search(text)
    if m:
        out["l2_power_W"] = float(m.group(1))
    return out


# ── NVMain endurance ───────────────────────────────────────────


# NVMain stats schema (from nv-NVmain TU-Dortmund fork output):
#   i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0.subarray0.worstCaseEndurance 476
#   i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0.subarray0.writes 41984
# worstCaseEndurance is the REMAINING life of the
# worst cell (lower = closer to failure). writes_per_cell_consumed =
# EnduranceDistMean - worstCaseEndurance for the worst cell. A cell at
# endurance=0 has hit its limit; stuck_after_wear classifies that row.
# `worstCaseWrite` is a TIMING stat (ncycle_t maxDelay), not a write
# counter, so it is not read here.
_RE_WORST_ENDURANCE = re.compile(
    r"\.worstCaseEndurance\s+([0-9]+)", re.IGNORECASE
)
# MaxWritesPerCell form, printed by older NVMain branches.
_RE_MAX_WRITES_LEGACY = re.compile(
    r"MaxWritesPerCell\s*=\s*([0-9]+)", re.IGNORECASE
)
_RE_ENDURANCE_FAIL = re.compile(
    r"EnduranceFailure(?:Count)?\s*=\s*([0-9]+)", re.IGNORECASE
)
# Count of corrections performed by the active
# FaultModel (ECP allocates a pointer from the per-line pool each
# time a cell would otherwise have been declared dead). Summed
# across subarrays; producer reports the total.
_RE_FAULT_CORRECTED = re.compile(
    r"\.faultCorrectedCount\s+([0-9]+)", re.IGNORECASE
)

# Initial endurance mean read from the NVMain config file (so the
# producer is decoupled from a specific BitModel threshold).
_RE_ENDURANCE_MEAN = re.compile(
    r"^\s*EnduranceDistMean\s+([0-9]+)\s*$", re.MULTILINE
)


def parse_nvmain_stats(
    m5out_dir: str,
    nvmain_config: Optional[str] = None,
) -> Dict[str, Any]:
    """NVMain endurance producer.

    Reads `m5out/NVMainStats.log` for endurance metrics. Schema:
      worstCaseEndurance = REMAINING life of the worst cell. Lower =
        closer to failure. writes_per_cell_consumed =
        EnduranceDistMean - worstCaseEndurance.
      worstCaseEndurance == 0 means at least one cell hit its limit
        -> endurance_failed = True.

    `nvmain_config` lets the producer read the initial EnduranceDistMean
    so writes-consumed is computed from the same threshold the
    simulation used. Falls back to a heuristic when the config is
    unavailable.
    """
    path = Path(m5out_dir) / "NVMainStats.log"
    if not path.exists():
        return {}

    text = path.read_text(errors="replace")
    # Read EnduranceDistMean from the NVMain config (when provided).
    endurance_mean = 0
    if nvmain_config:
        try:
            cfg_text = Path(nvmain_config).read_text(errors="replace")
            m = _RE_ENDURANCE_MEAN.search(cfg_text)
            if m:
                endurance_mean = int(m.group(1))
        except OSError:
            pass

    min_remaining: Optional[int] = None
    parsed_anything = False
    for m in _RE_WORST_ENDURANCE.finditer(text):
        v = int(m.group(1))
        if min_remaining is None or v < min_remaining:
            min_remaining = v
        parsed_anything = True

    # MaxWritesPerCell form (older NVMain).
    legacy_max_writes = 0
    for m in _RE_MAX_WRITES_LEGACY.finditer(text):
        legacy_max_writes = max(legacy_max_writes, int(m.group(1)))
        parsed_anything = True
    failures = 0
    for m in _RE_ENDURANCE_FAIL.finditer(text):
        failures += int(m.group(1))
        parsed_anything = True

    # Sum ECP corrections across all subarrays.
    ecp_corrected = 0
    ecp_found = False
    for m in _RE_FAULT_CORRECTED.finditer(text):
        ecp_corrected += int(m.group(1))
        ecp_found = True
        parsed_anything = True

    out: Dict[str, Any] = {}
    if parsed_anything:
        if min_remaining is not None:
            # writes_per_cell_consumed on the worst cell.
            if endurance_mean and endurance_mean > min_remaining:
                writes_consumed = endurance_mean - min_remaining
            else:
                # No config or remaining > mean (shouldn't happen). Fall
                # back to "we know endurance was tracked but not how much
                # was consumed."
                writes_consumed = 0
            out["dram_writes_per_cell_max"] = writes_consumed
            out["endurance_failed"] = (min_remaining == 0) or (failures > 0)
        else:
            out["dram_writes_per_cell_max"] = legacy_max_writes
            out["endurance_failed"] = failures > 0
        if ecp_found:
            # Surface the per-row ECP correction total. Always emitted
            # when the stat is present in NVMainStats.log so the
            # column distinguishes ECP-on (any value, including 0)
            # from ECP-off (column blank).
            out["ecp_corrected_count"] = ecp_corrected
    return out


# ── Orchestrator ───────────────────────────────────────────────────────────


def populate_result_from_m5out(
    result: Any,
    m5out_dir: str,
    *,
    fault_target: str = "register",
    mem_backend: str = "gem5_builtin",
    mcpat_enabled: bool = False,
    mcpat_template: Optional[str] = None,
    mcpat_binary: str = "mcpat",
    translator: str = "scripts/gem5_to_mcpat.py",
    nvmain_config: Optional[str] = None,
) -> None:
    """Apply all relevant producers to the given InjectionResult.

    Each producer is gated on what the campaign actually requested:
      - cache producer runs only for a fault in a cache's data, check bits,
        tags or coherence state
      - DRAMsim3 producer runs only when mem_backend == "dramsim3"
      - NVMain producer runs only when mem_backend == "nvmain"
      - McPAT producer runs only when mcpat_enabled is True

    Producers return {} when their input file is absent; we silently skip.
    Any non-empty result dict has its keys assigned onto `result` as attrs.
    """
    if not os.path.isdir(m5out_dir):
        logger.debug("m5out_dir %s missing - skipping producers", m5out_dir)
        return

    if fault_target.startswith(("cache_", "ecc_parity_")) or fault_target == "coherence":
        _apply(result, parse_cache_injection_report(m5out_dir))

    if fault_target.startswith(("cache_", "ecc_parity_")):
        # Cache ECC shadow-map verdict. Runs for both
        # cache_* (data-bit) and ecc_parity_* (check-bit) injections;
        # sets cache_ecc_engaged, cache_evicted_unread,
        # cache_ecc_corrected, cache_ecc_detected_bits, ecc_false_correct,
        # and may override outcome to latent_clean / latent_dirty /
        # detected / ecc_false_correct.
        _apply(result, parse_cache_ecc_verdict(m5out_dir))

    if fault_target == "dram":
        _apply(result, parse_dram_ecc_verdict(m5out_dir))

    if fault_target == "cache_tag_parity":
        # Tag-array parity verdict from BaseTags::findBlock.
        # Overrides outcome to tag_false_miss / tag_false_hit /
        # tag_latent based on the recorded verdict markers.
        _apply(result, parse_tag_parity_verdict(m5out_dir))

    if mem_backend == "dramsim3":
        _apply(result, parse_dramsim3_json(m5out_dir))

    if mem_backend == "nvmain":
        _apply(result, parse_nvmain_stats(m5out_dir, nvmain_config))

    if mcpat_enabled and mcpat_template:
        _apply(result, run_mcpat(m5out_dir, mcpat_template, mcpat_binary, translator))


def parse_resident_cache_fault(m5out_dir: str) -> Dict[str, Any]:
    """The state dump's cache_fault block (hfim-sim-gem5 >= 23.5.0, an
    in-place cache flip on a full-system platform): whether the flipped
    bit is still in the array where the run stopped (fim_exit), and
    whether its line is dirty there. {} when the dump has no such block.

    Resident needs the evidence that nothing wrote the flipped line after
    the flip (line_written false): a store of the very value the flip left
    would leave the byte unchanged, so the byte alone does not tell. A
    dump without that field gives no such evidence, and its fault is not
    resident.

    Sets cache_fault_resident and cache_fault_dirty;
    classifier.override_outcome_for_resident_cache_fault turns a masked
    row whose fault is resident into latent_clean / latent_dirty."""
    path = os.path.join(m5out_dir, "state_dump.json")
    try:
        with open(path) as fh:
            block = load_state_json(fh).get("cache_fault")
    except (OSError, ValueError):
        return {}
    if not isinstance(block, dict) or "resident" not in block:
        return {}
    resident = block.get("resident") is True and block.get("line_written") is False
    return {
        "cache_fault_resident": resident,
        "cache_fault_dirty": resident and block.get("dirty") is True,
    }


def _apply(result: Any, values: Dict[str, Any]) -> None:
    """Record a producer's columns on the row. Its outcome verdict too,
    unless the row's outcome is final (a rejected injection, an
    infrastructure failure): the device columns stay as evidence, the
    outcome does not change."""
    from fim.analysis.classifier import outcome_is_final
    final = outcome_is_final(result)
    for k, v in values.items():
        if k == "outcome" and final:
            continue
        setattr(result, k, v)
