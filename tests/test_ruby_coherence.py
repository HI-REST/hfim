# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ruby coherence subsystem.

Tests that lack their artefacts skip with a recipe.

Four assertions:
  - Ruby gem5.opt binary exists and runs (live)
  - FIMController validator accepts ruby_* targets (offline)
  - ruby_mshr campaign produces correctly-shaped report (live)
  - Ruby-vs-classic SDC delta measurable (live)
"""

from __future__ import annotations

import csv
import json
import os
import shlex
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from fim.core.simulator_manifest import find_package_source
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_SSH_HOST = os.environ.get("FIM_RUBY_HOST")
_DOCKER_IMAGE = "ghcr.io/gem5/ubuntu-22.04_all-dependencies:v23-0"

PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
_FIM_CTRL_CC = (
    PKG / "integration" / "simobjects-fim" / "fim" / "fim_controller.cc"
    if PKG else None
)
_RESULTS_DIR = _campaign_results()
_VALID_OUTCOMES = {
    "masked", "sdc", "detected", "crash", "timeout",
    "infrastructure_failure", "latent_clean", "latent_dirty",
    "stuck_after_wear", "ecc_false_correct",
    "tag_false_miss", "tag_false_hit", "tag_latent",
}

_RUBY_TARGETS = ("ruby_mshr", "ruby_tbe", "ruby_directory", "ruby_message_buffer")


def _ssh_reachable() -> bool:
    if shutil.which("ssh") is None:
        return False
    try:
        rc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
             "--", _SSH_HOST, "true"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10,
        ).returncode
        return rc == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _latest_campaign(prefix: str, *,
                     fault_target: str | None = None,
                     min_injections: int = 5,
                     seed: int | None = None) -> Path | None:
    if _RESULTS_DIR is None or not _RESULTS_DIR.is_dir():
        return None
    best: tuple[float, Path] | None = None
    for camp in _RESULTS_DIR.glob(f"{prefix}*"):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if int(meta.get("num_injections", 0)) < min_injections:
            continue
        if seed is not None and int(meta.get("seed", -1)) != seed:
            continue
        if fault_target is not None:
            targets = meta.get("target_types") or []
            if fault_target not in targets:
                continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


def _outcomes(camp: Path) -> Counter:
    with (camp / "injections.csv").open() as f:
        return Counter(r["outcome"] for r in csv.DictReader(f))


@pytest.mark.live_simulator
def test_ruby_binary_available():
    """Ruby gem5.opt exists on server, --help exits 0, and
    buildEnv reports PROTOCOL=MESI_Two_Level + USE_RISCV_ISA=True.

    The binary needs the gem5 docker image to satisfy its libpython
    dependency; host execution fails with libpython3.10.so missing.
    """
    if not _SSH_HOST:
        pytest.skip("set FIM_RUBY_HOST to select a live gem5 host")
    gem5_dir = os.environ.get("GEM5_DIR")
    assert gem5_dir and os.path.isabs(gem5_dir), "set GEM5_DIR to the remote gem5 source directory"
    ruby_relative = "build/RISCV_MESI_Two_Level/gem5.opt"
    ruby_bin = shlex.quote(f"{gem5_dir}/{ruby_relative}")
    if not _ssh_reachable():
        pytest.skip("the configured gem5 host is unreachable")
    # Existence + mode check via SSH stat first - fast, cheap signal.
    stat = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "--", _SSH_HOST,
         f"test -x {ruby_bin} && stat -c '%s' {ruby_bin}"],
        capture_output=True, text=True, timeout=30,
    )
    assert stat.returncode == 0, (
        f"{ruby_bin} missing or not executable on server. "
        f"Build the Ruby (MESI_Two_Level) gem5.opt first. "
        f"stderr={stat.stderr.strip()}"
    )
    size_bytes = int(stat.stdout.strip())
    assert size_bytes > 100_000_000, (
        f"{ruby_bin} is only {size_bytes} bytes; a real gem5.opt "
        f"is hundreds of MB. Build likely truncated."
    )
    # --help exits 0 AND buildEnv banner mentions MESI_Two_Level.
    # We use the python -c form because --build-info has an unrelated
    # AttributeError in nv-gem5 (m5.defines.gem5Version missing).
    docker_cmd = (
        f"docker run --rm --user $(id -u):$(id -g) "
        f"-v {shlex.quote(gem5_dir + ':/work/nv-gem5')} -w /work/nv-gem5 "
        f"{_DOCKER_IMAGE} bash -c "
        f"\"/work/nv-gem5/{ruby_relative} "
        f"-c 'import m5; "
        f"d=dict(m5.defines.buildEnv); "
        f"print(\\\"PROTOCOL=\\\"+d[\\\"PROTOCOL\\\"]); "
        f"print(\\\"USE_RISCV_ISA=\\\"+str(d[\\\"USE_RISCV_ISA\\\"]))'\""
    )
    banner = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "--", _SSH_HOST, docker_cmd],
        capture_output=True, text=True, timeout=120,
    )
    out = banner.stdout + banner.stderr
    assert banner.returncode == 0, (
        f"gem5.opt invocation failed (rc={banner.returncode}). "
        f"output={out[-2000:]}"
    )
    assert "PROTOCOL=MESI_Two_Level" in out, (
        f"banner doesn't confirm MESI_Two_Level protocol. "
        f"This binary may be a stale classic-cache build. "
        f"output={out[-1000:]}"
    )
    assert "USE_RISCV_ISA=True" in out, (
        f"banner doesn't confirm RISCV ISA. "
        f"output={out[-1000:]}"
    )


@needs_pkg
def test_ruby_targets_in_validator():
    """fim_controller.cc accepts ruby_* target_type strings.

    Offline source grep, same pattern as the ultra-target validator
    gate. Skips while fim_controller.cc has no
    injectRubyControllerFault.
    """
    if not _FIM_CTRL_CC.is_file():
        pytest.skip(
            f"{_FIM_CTRL_CC} not found. "
            f"hfim-sim-gem5/integration may not be checked out locally."
        )
    src = _FIM_CTRL_CC.read_text()
    matched = [t for t in _RUBY_TARGETS if t in src]
    if not matched:
        pytest.skip(
            "no ruby_* target_type strings in fim_controller.cc. "
            "Implementation steps:\n"
            "  1. Open <hfim-sim-gem5>/integration/simobjects-fim/fim/fim_controller.cc\n"
            "  2. Add injectRubyControllerFault method dispatching on "
            "target_type in {ruby_mshr, ruby_tbe, ruby_directory, "
            "ruby_message_buffer}.\n"
            "  3. Friend-class hook from Ruby's AbstractController "
            "(src/mem/ruby/slicc_interface/AbstractController.hh)."
        )
    # With the Ruby targets present, this is a real assertion.
    assert "ruby_mshr" in matched, (
        f"ruby_mshr is the minimum required target. Found: {matched}"
    )


@pytest.mark.live_simulator
def test_ruby_mshr_report_shape():
    """ruby_mshr campaign injection_report has ruby_mshr in
    fault_type and non-empty target identifier.

    Needs the campaign-layer dispatch and the coherence_pingpong benchmark.
    """
    camp = _latest_campaign(
        "coherence_pingpong_riscv64_",
        fault_target="ruby_mshr",
        min_injections=5,
        seed=7,
    )
    if camp is None:
        pytest.skip(
            "Needs coherence_pingpong ruby_mshr seed=7 n>=5.\n"
            "Recipe (campaign-layer plumbing + benchmark): "
            + campaign_recipe("coherence_pingpong", "riscv64",
                              simulator_backend="gem5-ruby", target_types=["ruby_mshr"],
                              num_injections=10, seed=7)
        )
    reports = sorted(camp.glob("injection_*/injection_report.json"))
    assert reports, (
        f"{camp.name} has zero injection_report.json files. "
        "Ruby producer wiring broken."
    )
    sample = json.loads(reports[0].read_text())
    fault_type = (sample.get("fault_type") or sample.get("target_type") or "")
    target = sample.get("target") or sample.get("target_name") or ""
    assert "ruby_mshr" in (fault_type + target).lower(), (
        f"{reports[0]} fault_type/target don't mention ruby_mshr. "
        f"Sample: {sample}"
    )


@pytest.mark.live_simulator
def test_ruby_vs_classic_sdc_delta():
    """Same-benchmark coherence_pingpong register-injection
    SDC rates differ by >= 0.10 absolute between Ruby and classic.

    Either direction is a publishable result.
    """
    ruby = _latest_campaign(
        "coherence_pingpong_riscv64_ruby_",
        fault_target="register",
        min_injections=10,
        seed=7,
    )
    classic = _latest_campaign(
        "coherence_pingpong_riscv64_classic_",
        fault_target="register",
        min_injections=10,
        seed=7,
    )
    if ruby is None or classic is None:
        pytest.skip(
            "Needs matched seed=7 coherence_pingpong runs:\n"
            "  - Ruby: --simulator gem5-ruby --fault register\n"
            "  - classic: --simulator gem5 --fault register"
        )
    r_c = _outcomes(ruby)
    c_c = _outcomes(classic)
    r_total = sum(r_c.values()) or 1
    c_total = sum(c_c.values()) or 1
    r_sdc = r_c.get("sdc", 0) / r_total
    c_sdc = c_c.get("sdc", 0) / c_total
    delta = abs(r_sdc - c_sdc)
    assert delta >= 0.10, (
        f"Ruby SDC {r_sdc:.3f} ({ruby.name}) vs classic SDC "
        f"{c_sdc:.3f} ({classic.name}); delta={delta:.3f} < 0.10. "
        f"This IS a finding - document it, don't "
        f"silently fail."
    )
