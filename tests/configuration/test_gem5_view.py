# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The gem5 View.

Gem5SimulatorController acts on a Gem5View built by gem5_view() from the
resolved configuration and the Simulator Install; it reads no key. The
reach probes of the View's Settings run through the controller
(tests/artifacts/test_setting_reach.py, view gem5_run). Writing them found
three Settings gem5 ignored without a word: dram_ecc_enabled without a DRAM
error model, dram_multi_bit_count without multi_bit and dram_row_size
without row. They are refused at resolution now.
"""
import dataclasses

import pytest
import yaml

from fim.core.configuration import schema
from fim.core.gem5_launch import Gem5Launch, Gem5View
from fim.utils.config import ConfigValidationError, load_config
from tests.configuration import inventory

BASE = {"benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["memory"],
        "fault_model": "single_bit_flip", "timeout": 10, "simulator_backend": "gem5",
        "memory_start": 0x1000, "memory_end": 0x2000}


def _load(tmp_path, **changes):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({**BASE, **changes}))
    return load_config(str(path))


@pytest.mark.parametrize("changes,refused", [
    ({"dram_ecc_enabled": True}, "dram_ecc_enabled acts only with a dram_error_model"),
    ({"dram_multi_bit_count": 3}, "dram_multi_bit_count acts only with dram_error_model: multi_bit"),
    ({"dram_row_size": 4096, "dram_error_model": "single_bit"}, "dram_row_size acts only with dram_error_model: row"),
])
def test_a_dram_setting_without_its_model_is_refused(tmp_path, monkeypatch, changes, refused):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigValidationError, match=refused):
        _load(tmp_path, **changes)


def test_a_dram_setting_with_its_model_loads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = _load(tmp_path, dram_error_model="row", dram_row_size=4096, dram_ecc_enabled=True)
    assert config["dram_row_size"] == 4096


def test_every_view_field_is_a_setting_a_machine_fact_or_a_run_fact():
    """Schema rule 2: a View field exists only for a declared Setting."""
    declared = set(schema.BY_KEY) | set(schema.RUN_FACTS)
    others = {"launch"}
    fields = {f.name for f in dataclasses.fields(Gem5View)} - others
    assert not fields - declared, sorted(fields - declared)
    launch_extra = {"timeout_seconds", "num_cpus", "docker_image", "docker_env", "is_ruby",
                    "cpu_model_reason", "enforces_instruction_budget", "guest_output_option",
                    "guest_output_files"}
    launch_fields = {f.name for f in dataclasses.fields(Gem5Launch)} - launch_extra
    assert not launch_fields - declared, sorted(launch_fields - declared)


def test_the_gem5_controller_reads_no_configuration_key():
    rows = [r for r in inventory.scan() if r[0] == "fim/core/gem5_simulator.py"
            and r[1] in ("key", "write", "copy")]
    assert not rows, rows
