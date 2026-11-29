# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The results View.

The campaign, the runner, the injection file writer and the results store
take the output directory, the Golden directory fallback, the results:
section, the results store and continue_on_error from a ResultsSpec and read
none of those keys. The behaviour is covered by tests/test_injection_file_writer.py
and the campaign runner tests.
"""
import dataclasses

import pytest

from fim.core.configuration import schema
from fim.core.results_view import ResultsSpec, results_section, results_spec
from fim.utils.injection_file_writer import InjectionFileWriter, InjectionFileWriterError
from tests.configuration import inventory

KEYS = {"output_dir", "golden_dir", "results", "results_store", "continue_on_error",
        "save_per_injection", "save_uart_output", "save_register_dump",
        "save_observable_state", "cleanup_injections"}
CONSUMERS = ("fim/campaigns/base_campaign.py", "fim/scripts/run_campaign.py",
             "fim/utils/injection_file_writer.py", "fim/core/results_store.py")


def test_the_consumers_read_no_results_key():
    rows = [r for r in inventory.scan() if r[0] in CONSUMERS and r[2] in KEYS
            and r[1] in ("key", "write", "alias")]
    assert not rows, rows


def test_every_field_is_a_setting_or_a_results_field():
    names = {f.name for f in dataclasses.fields(ResultsSpec)}
    assert names <= set(schema.BY_KEY) | set(schema.RESULTS_FIELDS)


def test_defaults():
    spec = results_spec({"benchmark": "fib"})
    assert spec.output_dir == "results" and spec.continue_on_error
    assert spec.save_per_injection and not spec.save_register_dump and not spec.cleanup_injections
    assert spec.golden_dir_for() == "golden/fib"
    assert spec.golden_dir_for("/bound") == "/bound"
    assert results_spec({"golden_dir": "g"}).golden_dir_for() == "g"
    assert spec.campaign_dir("c1") == "results/c1"


def test_the_section_is_checked():
    with pytest.raises(TypeError):
        results_section("not a dict")
    with pytest.raises(TypeError):
        results_section({"save_uart_output": "yes"})
    assert results_section({"save_uart_output": False}).save_uart_output is False


def test_the_writer_takes_a_spec_or_a_section(tmp_path):
    spec = results_spec({"results": {"save_per_injection": False}})
    assert InjectionFileWriter(tmp_path, spec).save_per_injection is False
    assert InjectionFileWriter(tmp_path, {"save_per_injection": False}).save_per_injection is False
    with pytest.raises(InjectionFileWriterError):
        InjectionFileWriter(tmp_path, {"save_register_dump": 1})
