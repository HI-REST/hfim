# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The golden run View.

run_golden takes the binaries, the packaged simulator, the checkpoint
locations, the register dump switch and its observation settings from a
GoldenSpec (and the launch from QemuLaunch) and reads no key. The
behaviour is covered by tests/test_run_golden*.py.
"""
import dataclasses

from fim.core.configuration import schema
from fim.core.golden_view import (GoldenSpec, compared_variables, default_completion_patterns,
                                  golden_spec, memory_regions)
from tests.configuration import inventory


def test_run_golden_reads_no_key():
    rows = [r for r in inventory.scan() if r[0] == "fim/scripts/run_golden.py"
            and r[1] in ("key", "write", "alias")]
    assert not rows, rows


def test_every_field_is_a_setting():
    names = {f.name for f in dataclasses.fields(GoldenSpec)}
    derived = {"save_register_dump", "observables_stated", "included_files",
               "checkpoint_stated", "template_simulator"}
    assert names - derived <= set(schema.BY_KEY)


def test_explicit_patterns_always_end_the_run():
    spec = golden_spec({"completion_patterns": ["DONE"], "observable_outputs": {}})
    assert spec.golden_completion_patterns(fim_exit_known=True) == ["DONE"]


def test_the_defaults_need_observables_and_no_fim_exit():
    spec = golden_spec({"observable_outputs": {"variables": []}, "detection_string": "DMR!"})
    assert spec.golden_completion_patterns(fim_exit_known=False) == ["DMR!", "VERIFICATION PASSED"]
    assert spec.golden_completion_patterns(fim_exit_known=True) is None
    assert golden_spec({}).golden_completion_patterns(fim_exit_known=False) is None
    assert default_completion_patterns(None) == ["VERIFICATION PASSED", "MISMATCH"]


def test_witness_only_variables_are_not_compared():
    obs = {"variables": [{"name": "a"}, {"name": "w", "compare": False}],
           "memory_regions": [{"start": 1}]}
    assert [v["name"] for v in compared_variables(obs)] == ["a"]
    assert memory_regions(obs) == [{"start": 1}]
    assert compared_variables(None) == [] and memory_regions(None) == []


def test_the_register_dump_switch():
    assert golden_spec({"results": {"save_register_dump": True}}).save_register_dump
    assert not golden_spec({}).save_register_dump
    assert not golden_spec(None).save_register_dump
