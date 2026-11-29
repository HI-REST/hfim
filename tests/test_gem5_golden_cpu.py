# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The gem5 golden runs on the CPU its Golden Record names.

Resolution derives cpu_model for gem5 (TimingSimpleCPU for a
cache, coherence or Ruby target when unstated), the Golden Record hashes it,
and the injections run it. The golden takes the CPU from the same gem5 View,
so a cache target's reference is measured on the CPU its injections use,
not a fixed AtomicSimpleCPU. Here the golden's gem5 command line is recorded (no gem5 runs)
and its --cpu-type is compared with the resolved value.
"""
import subprocess
import textwrap

import pytest

from fim.core import gem5_controller
from fim.core.configuration.resolver import resolve
from fim.core.gem5_controller import DEFAULT_CPU_MODEL, GEM5Controller
from fim.core.gem5_launch import gem5_launch

TARGETS = [
    ("gem5", "cache_l1d", "TimingSimpleCPU"),
    ("gem5", "coherence", "TimingSimpleCPU"),
    ("gem5-ruby", "ruby_directory", "TimingSimpleCPU"),
    ("gem5", "register", "AtomicSimpleCPU"),
    ("gem5", "memory", "AtomicSimpleCPU"),
]


def _golden_cpu(tmp_path, monkeypatch, config):
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "FIM_GEM5_LD_PATH"):
        monkeypatch.delenv(var, raising=False)
    seen = []

    def record(cmd, *a, **k):
        seen.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", record)
    controller = GEM5Controller(**gem5_launch(config).controller_kwargs())
    try:
        controller.run_golden(benchmark_elf=str(tmp_path / "b.elf"), max_instructions=0,
                              output_dir=str(tmp_path / "golden"))
    except Exception:
        pass  # no gem5 ran, so there is no output to read; the argv is what matters
    golden = [c for c in seen if any("fim_golden" in a or "fim_inject" in a for a in c)]
    assert golden, seen
    cpus = [a.split("=", 1)[1] for a in golden[0] if a.startswith("--cpu-type=")]
    return cpus[0], controller.cpu_model


@pytest.mark.parametrize("backend,target,expected", TARGETS)
def test_the_golden_runs_the_cpu_the_record_names(tmp_path, monkeypatch, backend, target, expected):
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    extra = "auto_registers: true\n" if target == "register" else (
        "memory_start: 0x1000\nmemory_end: 0x2000\n" if target == "memory" else "")
    p = tmp_path / "c.yaml"
    p.write_text(textwrap.dedent(f"""\
        benchmark: b
        fault_model: single_bit_flip
        num_injections: 1
        seed: 1
        timeout: 10
        simulator_backend: {backend}
        target_types: [{target}]
        gem5_binary: {binary}
        golden_config: /c/fim_golden.py
        inject_config: /c/fim_inject.py
        """) + extra)
    config = resolve(str(p))
    recorded = config.get("cpu_model") or DEFAULT_CPU_MODEL   # what the Golden Record names
    golden, injections = _golden_cpu(tmp_path, monkeypatch, config)
    assert golden == recorded == injections == expected
