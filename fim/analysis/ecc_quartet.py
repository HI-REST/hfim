# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache ECC live validation quartet.

Loads a 4-campaign quartet (baseline_off / baseline_on / twobit_on /
parity_on) and computes per-quartet metrics that check the cache ECC
and ECC check-bit (parity) behaviour together.

The quartet is a set of matched-seed campaigns where the ONLY variable
is the ECC config (or the multi_bit_count). Without the matched-seed control, an
ECC-on vs ECC-off comparison can't distinguish the ECC oracle's
effect from workload-level noise.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


# Derived from the Outcome enum (single source of truth).
from fim.analysis.classifier import SILICON_OUTCOMES  # noqa: E402
from fim.analysis.csv_io import ensure_injections_field_limit  # noqa: E402


class QuartetIntegrityError(ValueError):
    """Raised when a quartet's campaigns disagree on a load-bearing key
    (seed, benchmark, gem5_opt_sha), or required arms are missing."""


@dataclass
class EccQuartetReport:
    quartet_id: str = ""
    per_count_rate: Dict[str, float] = field(default_factory=dict)
    sample_sizes: Dict[str, int] = field(default_factory=dict)
    # The six metrics the brief identifies as the falsifier-shaped
    # signals. All are rates over silicon-side outcomes (FAIL*).
    ecc_off_sdc_rate: float = 0.0
    ecc_on_sdc_rate: float = 0.0
    ecc_on_detected_rate: float = 0.0
    ecc_on_false_correct_rate: float = 0.0
    ecc_on_latent_clean_rate: float = 0.0
    ecc_on_latent_dirty_rate: float = 0.0


REQUIRED_ARMS = ("baseline_off", "baseline_on", "twobit_on", "parity_on")


def _silicon_rate(rows: List[dict], outcome: str) -> float:
    """Fraction of rows whose outcome == `outcome`, denominator =
    rows with any silicon-side outcome (FAIL*).
    """
    valid = [r for r in rows if r.get("outcome") in SILICON_OUTCOMES]
    if not valid:
        return 0.0
    return sum(1 for r in valid if r["outcome"] == outcome) / len(valid)


def load_quartet(manifest_path: str | Path) -> EccQuartetReport:
    """Load a quartet manifest and compute the EccQuartetReport.

    Raises QuartetIntegrityError if seeds disagree, gem5_opt_sha
    disagrees, the benchmark differs, or any required arm is missing.
    """
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text())

    campaigns = manifest.get("campaigns", {})
    missing = [a for a in REQUIRED_ARMS if a not in campaigns]
    if missing:
        raise QuartetIntegrityError(
            f"missing required arm(s): {missing}"
        )

    # Integrity: seed + benchmark + gem5_opt_sha must agree across arms.
    seeds: set = set()
    benchmarks: set = set()
    binaries: set = set()
    arm_rows: Dict[str, List[dict]] = {}
    for arm, info in campaigns.items():
        camp_dir = Path(info["path"])
        meta_path = camp_dir / "metadata.json"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                seeds.add(meta.get("seed"))
                # Benchmark name strips arch suffix for comparability.
                bench = (meta.get("benchmark", "") or "").split("_riscv")[0]
                benchmarks.add(bench)
            except (OSError, json.JSONDecodeError):
                pass
        if "gem5_opt_sha" in info:
            binaries.add(info["gem5_opt_sha"])
        csv_path = camp_dir / "injections.csv"
        if not csv_path.is_file():
            raise QuartetIntegrityError(
                f"arm {arm}: injections.csv missing at {csv_path}"
            )
        ensure_injections_field_limit()
        with csv_path.open() as fh:
            arm_rows[arm] = list(csv.DictReader(fh))

    if len(seeds - {None}) > 1:
        raise QuartetIntegrityError(f"seed mismatch across arms: {seeds}")
    if len(benchmarks - {""}) > 1:
        raise QuartetIntegrityError(
            f"benchmark mismatch across arms: {benchmarks}"
        )
    if len(binaries) > 1:
        raise QuartetIntegrityError(
            f"gem5_opt_sha mismatch across arms: {binaries}"
        )

    report = EccQuartetReport(
        quartet_id=manifest.get("quartet_id", manifest_path.parent.name),
    )
    for arm, rows in arm_rows.items():
        report.sample_sizes[arm] = len(rows)

    off = arm_rows["baseline_off"]
    on = arm_rows["baseline_on"]
    twobit = arm_rows["twobit_on"]
    parity = arm_rows["parity_on"]

    report.ecc_off_sdc_rate = _silicon_rate(off, "sdc")
    report.ecc_on_sdc_rate = _silicon_rate(on, "sdc")
    report.ecc_on_detected_rate = _silicon_rate(twobit, "detected")
    report.ecc_on_false_correct_rate = _silicon_rate(
        parity, "ecc_false_correct"
    )
    report.ecc_on_latent_clean_rate = _silicon_rate(on, "latent_clean")
    report.ecc_on_latent_dirty_rate = _silicon_rate(on, "latent_dirty")
    return report


def build_quartet_overrides(
    benchmark: str,
    seed: int = 7,
    n: int = 20,
    cpu_model: str = "TimingSimpleCPU",
) -> Dict[str, Dict[str, object]]:
    """The campaign keys of the four quartet arms.

    Returns a dict mapping arm name to the keys of that arm's campaign
    file. The arms share benchmark, seed, injection count and CPU model,
    and differ only in the ECC setting, the multi-bit count or the
    target. Each arm's campaign_label names its result directory
    `<benchmark>_ecc_<arm>_<timestamp>`.
    """
    common = {
        "benchmark": benchmark,
        "simulator_backend": "gem5",
        "cpu_model": cpu_model,
        "num_injections": n,
        "seed": seed,
    }
    arms = {
        "baseline_off": {"target_types": ["cache_l1d"], "cache_ecc_enabled": False},
        "baseline_on": {"target_types": ["cache_l1d"], "cache_ecc_enabled": True},
        "twobit_on": {"target_types": ["cache_l1d"], "cache_ecc_enabled": True,
                      "multi_bit_count": 2},
        "parity_on": {"target_types": ["ecc_parity_l1d"], "cache_ecc_enabled": True},
    }
    return {arm: {**common, "campaign_label": f"ecc_{arm}", **keys}
            for arm, keys in arms.items()}
