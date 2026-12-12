# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""DRAM physics fault models.

The C++ FIMController applyDramFaultModel implements five DRAM
error-class behaviours (none/single_bit/multi_bit/row/retention).
The Python framework drives them via fim.yaml +
gem5_controller cmdline.
"""

from __future__ import annotations

import json as _json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


def test_validator_enum():
    """validate_config accepts the enum + rejects garbage."""
    from fim.utils.config import validate_config, ConfigValidationError

    base = {
        "benchmark": "x", "num_injections": 1, "seed": 7,
        "fault_model": "single_bit_flip", "bit_width": 64,
        "target_types": ["memory"], "timeout": 60,
        "memory_start": 0x1000, "memory_end": 0x2000,
        # bit_width 64 is the 8-byte access; wider than the access is refused.
        "memory_access_size": 8,
    }
    # Valid enum values.
    for v in ("none", "single_bit", "multi_bit", "row", "retention"):
        validate_config({**base, "dram_error_model": v})

    # Garbage rejected.
    with pytest.raises(ConfigValidationError):
        validate_config({**base, "dram_error_model": "rowhammer_v2"})


def test_cmdline_built_correctly(tmp_path, stub_gem5_binary):
    """gem5_controller appends DRAM args only when set,
    with the correct flag-per-model logic. Pure unit test on the
    cmdline builder.
    """
    from fim.core.gem5_controller import GEM5Controller, FaultSpec

    c = GEM5Controller(
        gem5_binary=stub_gem5_binary,
        inject_config="/tmp/fim_inject.py",
        memory_size="256MB",
        timeout_seconds=60,
    )

    spec = FaultSpec(
        target_type="memory", target_name="0x1000",
        fault_model="bit_flip", fault_mask=1,
        instruction_count=100, warmup_instructions=0,
    )

    # Patch _run_subprocess to capture extra_args without launching gem5.
    captured = {}
    def capture(self, config_script, outdir, extra_args, timeout,
                volume_mounts=None):
        captured["args"] = list(extra_args)
        # Return a minimal valid-shaped tuple per controller contract.
        return (
            type("R", (), {"returncode": 0, "stdout": "Exiting @ tick 1\n",
                           "stderr": ""})(),
            False, 0.1,
        )

    with patch.object(GEM5Controller, "_run_subprocess", capture):
        try:
            c.run_injection(
                benchmark_elf="/tmp/elf",
                checkpoint_dir="/tmp/ckp",
                fault_spec=spec,
                output_dir=str(tmp_path),
                dram_error_model="multi_bit",
                dram_multi_bit_count=4,
            )
        except Exception:
            # parse_stats etc may fail on the synthetic shape; we
            # only need the cmdline to have been captured.
            pass

    args = captured["args"]
    assert "--dram-error-model=multi_bit" in args, args
    assert "--dram-mbu-count=4" in args, args
    # Should NOT include row-size flag (non-row model).
    assert not any(a.startswith("--dram-row-size") for a in args), args
    # Should NOT include ecc flag (default False).
    assert "--dram-ecc" not in args, args


def test_cmdline_row_model(tmp_path, stub_gem5_binary):
    """Row model passes row-size, not mbu-count."""
    from fim.core.gem5_controller import GEM5Controller, FaultSpec

    c = GEM5Controller(
        gem5_binary=stub_gem5_binary,
        inject_config="/tmp/fim_inject.py",
        memory_size="256MB",
        timeout_seconds=60,
    )
    spec = FaultSpec(
        target_type="memory", target_name="0x1000",
        fault_model="bit_flip", fault_mask=1,
        instruction_count=100, warmup_instructions=0,
    )

    captured = {}
    def capture(self, config_script, outdir, extra_args, timeout,
                volume_mounts=None):
        captured["args"] = list(extra_args)
        return (
            type("R", (), {"returncode": 0, "stdout": "Exiting @ tick 1\n",
                           "stderr": ""})(),
            False, 0.1,
        )

    with patch.object(GEM5Controller, "_run_subprocess", capture):
        try:
            c.run_injection(
                benchmark_elf="/tmp/elf",
                checkpoint_dir="/tmp/ckp",
                fault_spec=spec,
                output_dir=str(tmp_path),
                dram_error_model="row",
                dram_row_size=4096,
            )
        except Exception:
            pass

    args = captured["args"]
    assert "--dram-error-model=row" in args, args
    assert "--dram-row-size=4096" in args, args
    assert not any(a.startswith("--dram-mbu-count") for a in args), args


def test_cmdline_default_omits_dram_args(tmp_path, stub_gem5_binary):
    """Default (no dram_error_model) omits all DRAM flags."""
    from fim.core.gem5_controller import GEM5Controller, FaultSpec

    c = GEM5Controller(
        gem5_binary=stub_gem5_binary,
        inject_config="/tmp/fim_inject.py",
        memory_size="256MB",
        timeout_seconds=60,
    )
    spec = FaultSpec(
        target_type="memory", target_name="0x1000",
        fault_model="bit_flip", fault_mask=1,
        instruction_count=100, warmup_instructions=0,
    )

    captured = {}
    def capture(self, config_script, outdir, extra_args, timeout,
                volume_mounts=None):
        captured["args"] = list(extra_args)
        return (
            type("R", (), {"returncode": 0, "stdout": "Exiting @ tick 1\n",
                           "stderr": ""})(),
            False, 0.1,
        )

    with patch.object(GEM5Controller, "_run_subprocess", capture):
        try:
            c.run_injection(
                benchmark_elf="/tmp/elf",
                checkpoint_dir="/tmp/ckp",
                fault_spec=spec,
                output_dir=str(tmp_path),
            )
        except Exception:
            pass

    args = captured["args"]
    for prefix in ("--dram-error-model", "--dram-mbu-count",
                   "--dram-row-size", "--dram-ecc",
                   "--fault-persistence"):
        assert not any(a.startswith(prefix) for a in args), (
            f"default cmdline should NOT include {prefix}, "
            f"got {args}"
        )


@pytest.mark.live_simulator
def test_live_row_hammer_signature():
    """Live row-hammer campaign produces injection_report.json
    with fault_model=row (not the bit_flip default).
    """
    base = _campaign_results()
    if base is None or not base.is_dir():
        pytest.skip(CAMPAIGN_MISSING_REASON)
    # Find any campaign whose injection_report.json declares model="row".
    for camp in sorted(
        base.glob("*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        ir = camp / "injection_0001" / "injection_report.json"
        if not ir.is_file():
            continue
        try:
            d = _json.loads(ir.read_text())
        except (OSError, ValueError):
            continue
        # injection_report has fault_model="bit_flip"
        # always; the row-hammer signature is the `target` field
        # carrying "dram[...,model=row,bits=N]" because
        # injectDramFault's writeReport encodes the dispatch
        # branch into the target description.
        if "model=row" in (d.get("target") or ""):
            return  # passes by existence
    pytest.skip(
        "no row-hammer campaign yet. Run a gem5 campaign on "
        "benchmarks/fibonacci_row_hammer with --fault dram -n 3 --seed 7."
    )
