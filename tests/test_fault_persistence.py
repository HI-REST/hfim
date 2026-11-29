# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""fault_persistence (transient vs permanent)."""

from __future__ import annotations

from unittest.mock import patch

import pytest


def test_validator_enum():
    """validate_config accepts the enum + rejects garbage."""
    from fim.utils.config import validate_config, ConfigValidationError

    base = {
        "simulator_backend": "gem5", "benchmark": "x", "num_injections": 1, "seed": 7,
        "fault_model": "single_bit_flip", "bit_width": 64,
        "target_types": ["register"], "timeout": 60,
        "target_registers": ["x10"],
    }
    for v in ("transient", "permanent"):
        validate_config({**base, "fault_persistence": v})
    with pytest.raises(ConfigValidationError):
        validate_config({**base, "fault_persistence": "intermittent"})


def test_cmdline_emits_flag(tmp_path, stub_gem5_binary):
    """gem5_controller emits --fault-persistence=permanent
    when set; nothing when transient (default).
    """
    from fim.core.gem5_controller import GEM5Controller, FaultSpec

    c = GEM5Controller(
        gem5_binary=stub_gem5_binary,
        inject_config="/tmp/fim_inject.py",
        memory_size="256MB",
        timeout_seconds=60,
    )
    spec = FaultSpec(
        target_type="register", target_name="x10",
        fault_model="bit_flip", fault_mask=1,
        instruction_count=100, warmup_instructions=0,
    )

    def make_captor():
        captured = {}
        def capture(self, config_script, outdir, extra_args, timeout,
                    volume_mounts=None):
            captured["args"] = list(extra_args)
            return (
                type("R", (), {"returncode": 0,
                               "stdout": "Exiting @ tick 1\n",
                               "stderr": ""})(),
                False, 0.1,
            )
        return captured, capture

    # Permanent => flag present.
    captured1, capture1 = make_captor()
    with patch.object(GEM5Controller, "_run_subprocess", capture1):
        try:
            c.run_injection(
                benchmark_elf="/tmp/elf",
                checkpoint_dir="/tmp/ckp",
                fault_spec=spec,
                output_dir=str(tmp_path / "p"),
                fault_persistence="permanent",
            )
        except Exception:
            pass
    args1 = captured1["args"]
    assert "--fault-persistence=permanent" in args1, args1

    # Default => no flag.
    captured2, capture2 = make_captor()
    with patch.object(GEM5Controller, "_run_subprocess", capture2):
        try:
            c.run_injection(
                benchmark_elf="/tmp/elf",
                checkpoint_dir="/tmp/ckp",
                fault_spec=spec,
                output_dir=str(tmp_path / "t"),
            )
        except Exception:
            pass
    args2 = captured2["args"]
    assert not any(a.startswith("--fault-persistence") for a in args2), args2
