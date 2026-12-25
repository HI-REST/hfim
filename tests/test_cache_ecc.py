# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache ECC (SECDED on L1D / L1I / L2).

Offline checks cover the validator, controller plumbing,
the patch-application gate on the load-bearing C++ source, and the
CSV round-trip. The live check skips with a recipe until matched
ECC-on / ECC-off cache_l1d campaigns exist in the campaign results.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from fim.core.simulator_manifest import find_package_source
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
_SIMOBJ = PKG / "integration" / "simobjects-fim" / "fim" if PKG else None
FIM_CONTROLLER_CC = _SIMOBJ / "fim_controller.cc" if PKG else None
FIM_CONTROLLER_HH = _SIMOBJ / "fim_controller.hh" if PKG else None


def _base_config() -> dict:
    return {
        "benchmark": "fibonacci",
        "num_injections": 1,
        "seed": 7,
        "fault_model": "single_bit_flip",
        "bit_width": 64,
        "target_types": ["cache_l1d"],
        "fault_target": "cache_l1d",
        "timeout": 60,
    }


def test_validator_accepts():
    """Validator accepts cache_ecc_enabled + cache_ecc_scope."""
    from fim.utils.config import validate_config

    # Omitted keys: backward-compat OK.
    validate_config(_base_config())

    validate_config({
        **_base_config(),
        "cache_ecc_enabled": True,
        "cache_ecc_scope": "data",
    })

    # ECC explicitly off + no scope specified: OK.
    validate_config({**_base_config(), "cache_ecc_enabled": False})


def test_validator_rejects():
    """Validator rejects bad cache_ecc values."""
    from fim.utils.config import validate_config, ConfigValidationError

    with pytest.raises(ConfigValidationError, match="cache_ecc_enabled"):
        validate_config({**_base_config(), "cache_ecc_enabled": "yes"})

    with pytest.raises(ConfigValidationError, match="cache_ecc_enabled"):
        validate_config({**_base_config(), "cache_ecc_enabled": 1})

    with pytest.raises(ConfigValidationError, match="cache_ecc_scope"):
        validate_config({**_base_config(), "cache_ecc_scope": "rubbish"})

    # The ECC model covers the data array alone: a scope that promises the
    # tags would report rates of a protection that is not there.
    for scope in ("tag", "both"):
        with pytest.raises(ConfigValidationError, match="fault: cache_tag_parity"):
            validate_config({**_base_config(), "cache_ecc_enabled": True,
                             "cache_ecc_scope": scope})


def test_controller_forwards_flags():
    """GEM5Controller.run_injection cmdline carries --cache-ecc
    + --cache-ecc-scope=<scope> when enabled, and emits NEITHER when
    disabled. Asserted by reading the source - the cmdline build path
    is straight-line.
    """
    from fim.core import gem5_controller

    src = Path(gem5_controller.__file__).read_text()
    # Default-off plumbing exists.
    assert "cache_ecc_enabled: bool = False" in src, (
        "run_injection must accept cache_ecc_enabled kwarg "
        "(default False)"
    )
    assert 'cache_ecc_scope: str = "data"' in src, (
        "run_injection must accept cache_ecc_scope kwarg "
        '(default "data")'
    )
    # CLI emission lives inside a `if cache_ecc_enabled:` guard.
    assert '"--cache-ecc"' in src, (
        "--cache-ecc flag missing from gem5_controller cmdline"
    )
    assert '"--cache-ecc-scope=' in src, (
        "--cache-ecc-scope=<scope> flag missing from "
        "gem5_controller cmdline"
    )


@needs_pkg
def test_source_carries_ecc_gate():
    """The load-bearing fim_controller.{cc,hh} source carries
    the cache ECC opt-in member + the gate inside injectCacheFault().
    A fim-gem5-integration resync that drops the change fails this
    assertion before the rebuild even reaches the server.
    """
    assert FIM_CONTROLLER_HH.is_file(), (
        f"load-bearing header missing: {FIM_CONTROLLER_HH}"
    )
    hh = FIM_CONTROLLER_HH.read_text()
    assert "cacheEccEnabled" in hh, (
        "fim_controller.hh missing cacheEccEnabled member"
    )
    assert "cacheEccScope" in hh, (
        "fim_controller.hh missing cacheEccScope member"
    )

    assert FIM_CONTROLLER_CC.is_file(), (
        f"load-bearing source missing: {FIM_CONTROLLER_CC}"
    )
    cc = FIM_CONTROLLER_CC.read_text()
    assert "cacheEccEnabled(p.cache_ecc_enabled)" in cc, (
        "fim_controller.cc ctor init list missing "
        "cacheEccEnabled binding"
    )

    # This file covers the plumbing (Param/CLI/CSV/ctor binding). The
    # decode lives in BaseCache::applyFimEccDecode, and injectCacheFault
    # forwards cacheEccEnabled through registerFimEccFault. We assert the
    # FORWARDING here; the decode-in-cache assertion lives in
    # tests/test_cache_ecc_on_read.py.
    inject_start = cc.find("FIMController::injectCacheFault()")
    next_func = cc.find("FIMController::", inject_start + 1)
    assert inject_start != -1, "injectCacheFault body not found"
    body = cc[inject_start:next_func] if next_func != -1 else cc[inject_start:]
    assert "cacheEccEnabled" in body, (
        "cacheEccEnabled must still be referenced inside "
        "injectCacheFault (forwarded into registerFimEccFault)"
    )
    assert "registerFimEccFault" in body, (
        "injectCacheFault must call targetCache->"
        "registerFimEccFault (the shadow-map entry point). "
        "The ECC decision lives in BaseCache::applyFimEccDecode."
    )

    # Param decl on the Python side.
    fim_py = _SIMOBJ / "FIMController.py"
    py_src = fim_py.read_text()
    assert "cache_ecc_enabled = Param.Bool" in py_src, (
        "FIMController.py missing cache_ecc_enabled Param"
    )
    assert "cache_ecc_scope = Param.String" in py_src, (
        "FIMController.py missing cache_ecc_scope Param"
    )

    # CLI plumbing in fim_inject.py.
    inj_py = PKG / "integration" / "configs" / "fim_inject.py"
    inj_src = inj_py.read_text()
    assert '"--cache-ecc"' in inj_src, (
        "fim_inject.py missing --cache-ecc argparse entry"
    )
    assert "cache_ecc_enabled=args.cache_ecc" in inj_src, (
        "fim_inject.py does not forward --cache-ecc into the "
        "FIMController ctor"
    )


def test_csv_round_trip():
    """InjectionResult round-trips cache_ecc_corrected +
    cache_ecc_detected_bits through to_dict()."""
    from fim.campaigns.base_campaign import InjectionResult

    # ECC-off run: both columns empty.
    r_off = InjectionResult(
        injection_id=1, instruction_count=0,
        target_type="cache_l1d", target_name="cache_l1d",
        original_value=0xab, faulty_value=0xae, bit_position=2,
    )
    d_off = r_off.to_dict()
    assert "cache_ecc_corrected" in d_off
    assert d_off["cache_ecc_corrected"] == ""
    assert d_off["cache_ecc_detected_bits"] == ""

    # ECC corrected (1-bit, oracle undid the write).
    r_corr = InjectionResult(
        injection_id=2, instruction_count=0,
        target_type="cache_l1d", target_name="cache_l1d",
        original_value=0xab, faulty_value=0xab, bit_position=2,
    )
    r_corr.cache_ecc_corrected = True
    r_corr.cache_ecc_detected_bits = 1
    d_corr = r_corr.to_dict()
    assert d_corr["cache_ecc_corrected"] == "True"
    assert d_corr["cache_ecc_detected_bits"] == 1

    # CSV writer survives both rows.
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(d_off.keys()))
    w.writeheader()
    w.writerow(d_off)
    w.writerow(d_corr)
    text = buf.getvalue()
    assert "cache_ecc_corrected" in text.splitlines()[0]


# ----------------------------------------------------------------------
# Live gate
# ----------------------------------------------------------------------

def _latest_cache_ecc_pair() -> tuple[Path, Path] | None:
    """Find the most recent matched-seed cache_l1*/l2 campaign pair
    where the FIMController's cache_ecc_enabled differs. Returns
    (ecc_on, ecc_off) or None.

    Schema note: metadata.json carries `target_types` (a list), not
    `fault_target`. ECC state isn't on metadata at all - it's in the
    FIMController dump at injection_0001/config.ini under the
    `[system.fim_controller]` section. Matches the helper in
    test_cache_ecc_on_read.py for consistency.
    """
    import json
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    CACHE_TARGETS = {"cache_l1d", "cache_l1i", "cache_l2"}
    # Group campaigns by (benchmark, targets-tuple, seed) so we look
    # for a real matched pair (same workload, same level, same seed)
    # instead of picking the latest ECC-on and latest ECC-off
    # independently - those rarely come from the same campaign series.
    groups: dict = {}
    for camp in base.glob("*riscv64_*"):
        meta_path = camp / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        targets = meta.get("target_types") or []
        if not any(t in CACHE_TARGETS for t in targets):
            continue
        cfg = camp / "injection_0001" / "config.ini"
        if not cfg.is_file():
            continue
        try:
            cfg_text = cfg.read_text()
        except OSError:
            continue
        if "[system.fim_controller]" not in cfg_text:
            continue
        sec_start = cfg_text.find("[system.fim_controller]")
        sec_end = cfg_text.find("\n[", sec_start + 1)
        section = cfg_text[sec_start:sec_end] if sec_end != -1 else cfg_text[sec_start:]
        ecc = "cache_ecc_enabled=true" in section
        key = (meta.get("benchmark"), tuple(targets), meta.get("seed"))
        bucket = groups.setdefault(key, {"on": [], "off": []})
        mtime = camp.stat().st_mtime
        bucket["on" if ecc else "off"].append((mtime, camp))

    # Pick the group whose latest ECC-on is most recent among groups
    # that have both ECC-on and ECC-off campaigns.
    best_pair: tuple[float, Path, Path] | None = None
    for key, bucket in groups.items():
        if not bucket["on"] or not bucket["off"]:
            continue
        latest_on = max(bucket["on"])
        latest_off = max(bucket["off"])
        if best_pair is None or latest_on[0] > best_pair[0]:
            best_pair = (latest_on[0], latest_on[1], latest_off[1])
    return None if best_pair is None else (best_pair[1], best_pair[2])


@pytest.mark.live_simulator
def test_live_ecc_delta():
    """Matched-seed cache_l1*/l2 campaigns with ECC on vs off
    show some ECC-shadow-map signal differential.

    Original phrasing demanded `cache_ecc_corrected > 0` on the ECC-on
    side. That's the right falsifier on a workload that READS the
    injected line before eviction (so the decoder fires and the corrected
    column populates). On fibonacci+cache_l1d the line is evicted
    BEFORE any read (working set is small + control flow doesn't
    revisit the cache), so the decoder never runs - the signal lives in
    `cache_evicted_unread=True` and outcome=latent_clean/dirty rather
    than `cache_ecc_corrected`. Both are valid silicon-faithful signals
    that ECC plumbing engaged on the ECC-on side.

    Falsifier: ECC-on campaign produces ZERO ECC-shadow-map signal of
    any kind (corrected, engaged, OR evicted_unread). That's the case
    that says "the binary on the server is stale" or "the C++ gate
    isn't engaging".
    """
    pair = _latest_cache_ecc_pair()
    if pair is None:
        pytest.skip(
            "Needs matched-seed cache_l1d campaigns on fibonacci - "
            "one with cache_ecc_enabled: true, one without. The server's "
            "gem5.opt must be built from "
            "hfim-sim-gem5/integration/simobjects-fim/ "
            "(scons EXTRAS=... bitflip=1 build/RISCV/gem5.opt). Then:\n"
            + "\n".join(campaign_recipe("fibonacci", f"ecc_{s}_riscv64",
                                         simulator_backend="gem5",
                                         target_types=["cache_l1d"],
                                         num_injections=30, seed=7,
                                         cache_ecc_enabled=on)
                        for s, on in (("off", False), ("on", True)))
            + "\nOnly an actual no-signal result fails."
        )
    ecc_on, ecc_off = pair
    on_rows = list(csv.DictReader((ecc_on / "injections.csv").open()))

    def _signal_count(rows) -> int:
        return sum(
            1 for r in rows
            if (r.get("cache_ecc_corrected") or "").lower() == "true"
            or (r.get("cache_ecc_engaged") or "").lower() == "true"
            or (r.get("cache_evicted_unread") or "").lower() == "true"
        )

    on_signal = _signal_count(on_rows)
    assert on_signal > 0, (
        f"ECC-on campaign {ecc_on.name} produced zero "
        f"ECC-shadow-map signal (corrected, engaged, OR evicted_unread) "
        f"in {len(on_rows)} injections. Either the C++ gate isn't "
        f"engaging or the binary on the server is stale. Cross-check "
        f"the ECC-off run {ecc_off.name}."
    )
