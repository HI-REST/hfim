# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache ECC quartet harness tests.

Offline tests: module shape, validation, driver emission.
Live test: walk results/ecc_quartets/ for the most recent quartet and
assert the cache ECC outcome properties hold on it.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from fim.analysis.ecc_quartet import (
    EccQuartetReport,
    QuartetIntegrityError,
    build_quartet_overrides,
    load_quartet,
)


REPO_ROOT = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------
# EccQuartetReport shape
# ----------------------------------------------------------------------

def test_report_shape():
    r = EccQuartetReport()
    # All six required metrics must exist.
    for attr in (
        "ecc_off_sdc_rate",
        "ecc_on_sdc_rate",
        "ecc_on_detected_rate",
        "ecc_on_false_correct_rate",
        "ecc_on_latent_clean_rate",
        "ecc_on_latent_dirty_rate",
    ):
        assert hasattr(r, attr)
    # Sample sizes + quartet_id keys present.
    assert hasattr(r, "sample_sizes")
    assert hasattr(r, "quartet_id")


# ----------------------------------------------------------------------
# load_quartet validates seed + binary parity
# ----------------------------------------------------------------------

def _write_synthetic_quartet(root: Path, *, seed=7, benchmark="fibonacci",
                              gem5_sha="abc123", arm_overrides=None):
    """Construct a fake quartet on disk with 10 rows per arm."""
    arms = {}
    arm_overrides = arm_overrides or {}
    for arm in ("baseline_off", "baseline_on", "twobit_on", "parity_on"):
        adir = root / arm
        adir.mkdir(parents=True, exist_ok=True)
        meta = {
            "benchmark": f"{benchmark}_riscv64",
            "seed": arm_overrides.get(arm, {}).get("seed", seed),
        }
        (adir / "metadata.json").write_text(json.dumps(meta))
        # 10-row CSV with the outcome distribution per arm.
        rows = arm_overrides.get(arm, {}).get("rows", [
            {"outcome": "masked"} for _ in range(10)
        ])
        with (adir / "injections.csv").open("w") as fh:
            w = csv.DictWriter(fh, fieldnames=["outcome"])
            w.writeheader()
            w.writerows(rows)
        arms[arm] = {
            "campaign": f"campaigns/fibonacci_ecc_{arm}.yaml",
            "path": str(adir),
            "gem5_opt_sha": arm_overrides.get(arm, {}).get("sha", gem5_sha),
        }
    manifest = {
        "quartet_id": "test_quartet",
        "campaigns": arms,
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    return manifest_path


def test_load_quartet_validates(tmp_path):
    # Happy path.
    mp = _write_synthetic_quartet(tmp_path)
    report = load_quartet(mp)
    assert report.quartet_id == "test_quartet"
    assert set(report.sample_sizes.keys()) == {
        "baseline_off", "baseline_on", "twobit_on", "parity_on"
    }

    # Missing arm.
    bad = tmp_path / "missing"
    _write_synthetic_quartet(bad)
    bad_manifest = json.loads((bad / "manifest.json").read_text())
    del bad_manifest["campaigns"]["parity_on"]
    (bad / "manifest.json").write_text(json.dumps(bad_manifest))
    with pytest.raises(QuartetIntegrityError, match="missing required arm"):
        load_quartet(bad / "manifest.json")

    # Seed mismatch.
    seed_bad = tmp_path / "seedbad"
    _write_synthetic_quartet(
        seed_bad,
        arm_overrides={"parity_on": {"seed": 99}},
    )
    with pytest.raises(QuartetIntegrityError, match="seed mismatch"):
        load_quartet(seed_bad / "manifest.json")

    # Binary mismatch.
    bin_bad = tmp_path / "binbad"
    _write_synthetic_quartet(
        bin_bad,
        arm_overrides={"twobit_on": {"sha": "ffff"}},
    )
    with pytest.raises(QuartetIntegrityError, match="gem5_opt_sha"):
        load_quartet(bin_bad / "manifest.json")


# ----------------------------------------------------------------------
# Driver emits the 4 campaign files
# ----------------------------------------------------------------------

def test_driver_emits_overrides():
    overrides = build_quartet_overrides("fibonacci", seed=7, n=20)
    assert set(overrides.keys()) == {
        "baseline_off", "baseline_on", "twobit_on", "parity_on"
    }

    assert overrides["baseline_off"]["cache_ecc_enabled"] is False
    assert overrides["baseline_on"]["cache_ecc_enabled"] is True
    assert overrides["twobit_on"]["multi_bit_count"] == 2
    assert overrides["parity_on"]["target_types"] == ["ecc_parity_l1d"]

    # All four share benchmark, seed and n, and each names its own results.
    for arm, keys in overrides.items():
        assert keys["benchmark"] == "fibonacci", arm
        assert keys["seed"] == 7, f"{arm}: seed=7 missing"
        assert keys["num_injections"] == 20, f"{arm}: n=20 missing"
        assert keys["campaign_label"] == f"ecc_{arm}"


def test_every_quartet_key_is_a_campaign_key():
    from fim.core.configuration import schema
    for arm, keys in build_quartet_overrides("fibonacci").items():
        assert set(keys) <= set(schema.ACCEPTED_KEYS), arm


# ----------------------------------------------------------------------
# LIVE: most-recent quartet satisfies the cache ECC properties
# ----------------------------------------------------------------------

@pytest.mark.live_simulator
def test_live_quartet_satisfies_upstream():
    """Walk results/ecc_quartets/ for the most recent manifest.

    The quartet harness depends on the user running the 4 commands and
    populating the manifest's `path` fields. Until that happens, this
    test skips with the recipe.

    When green, all cache ECC outcome properties are validated by the
    same quartet.
    """
    quartet_root = REPO_ROOT / "results" / "ecc_quartets"
    if not quartet_root.is_dir():
        pytest.skip(
            "no quartet exists yet. Run:\n"
            "  python3 -m fim.scripts.run_ecc_quartet fibonacci\n"
            "...then run the 4 campaigns it writes, fill "
            "in `path` for each arm in the generated manifest.json, "
            "and re-run this test."
        )
    manifests = sorted(quartet_root.glob("*/manifest.json"),
                        key=lambda p: p.stat().st_mtime, reverse=True)
    if not manifests:
        pytest.skip("no manifest.json under results/ecc_quartets/")

    # Find the most recent fully-populated manifest (no FILL_ME_IN).
    fully_populated = None
    for m in manifests:
        try:
            data = json.loads(m.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        paths = [
            c.get("path") for c in data.get("campaigns", {}).values()
        ]
        if any(p == "FILL_ME_IN_AFTER_RUN" or not p for p in paths):
            continue
        if not all(Path(p).is_dir() for p in paths):
            continue
        fully_populated = m
        break
    if fully_populated is None:
        pytest.skip(
            "all quartet manifests have FILL_ME_IN_AFTER_RUN. "
            "Run the 4 campaigns, edit each arm's `path`, then "
            "re-run."
        )

    try:
        report = load_quartet(fully_populated)
    except QuartetIntegrityError as exc:
        pytest.fail(f"quartet integrity failed: {exc}")

    # No SDC on baseline_on.
    assert report.ecc_on_sdc_rate == 0.0, (
        f"baseline_on SDC rate "
        f"{report.ecc_on_sdc_rate:.3f} > 0"
    )
    # ECC-on SDC <= ECC-off SDC.
    assert report.ecc_on_sdc_rate <= report.ecc_off_sdc_rate, (
        f"ecc-on SDC {report.ecc_on_sdc_rate:.3f} > "
        f"ecc-off SDC {report.ecc_off_sdc_rate:.3f}"
    )
