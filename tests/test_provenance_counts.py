# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""provenance.json counts as failed exactly the rows injections.csv files
as framework rows, on every path a campaign ends by."""

import csv
import functools
import os
from unittest.mock import Mock, patch

import pytest

from fim.analysis.classifier import SILICON_OUTCOMES
from fim.campaigns.base_campaign import BaseCampaign, FaultSpec, InjectionResult
from fim.scripts.run_campaign import CampaignRunner

from tests.test_run_campaign import (mock_config_path, mock_golden_data,  # noqa: F401
                                     temp_dir)


def _ok(spec, uart="Test output\n", message=None):
    r = InjectionResult(injection_id=spec.index + 1, instruction_count=spec.instruction_count,
                        target_type="register", target_name="x10", original_value=1,
                        faulty_value=0, bit_position=0)
    r.uart_output = uart
    r.exit_code = 0
    r.completed = True
    r.crashed = False
    r.execution_time = 0.1
    # A backend's diagnostic on a run that finished (gem5 reports its own
    # teardown this way): the row is still a valid measurement.
    r.error_message = message
    return r


@pytest.fixture
def finalized(mock_config_path, mock_golden_data, temp_dir):  # noqa: F811
    with open(mock_config_path, "a") as f:
        f.write("continue_on_error: true\n")
    specs = [FaultSpec(index=i, instruction_count=100 * (i + 1), target_type="register",
                       target_name="x10", bit_position=0) for i in range(3)]

    def run_spec(spec):
        if spec.index == 1:
            raise RuntimeError("GDB did not connect")
        if spec.index == 0:
            return _ok(spec, message="teardown: simulator exited with status 1 after fim_exit")
        return _ok(spec)

    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        with patch("fim.scripts.run_campaign.CampaignProvenance") as prov_cls:
            runner = CampaignRunner(mock_config_path)
            with patch.object(runner, "_create_campaign") as create:
                c = Mock()
                c.campaign_id = "c1"
                c.output_dir = os.path.join(temp_dir, "results", "c1")
                os.makedirs(c.output_dir, exist_ok=True)
                c.faultlist = specs
                c.build_faultlist.return_value = specs
                c._run_single_injection_from_spec.side_effect = run_spec
                c._create_error_result = functools.partial(
                    BaseCampaign._create_error_result, c)
                if hasattr(BaseCampaign, "_planned_fault_spec"):
                    c._planned_fault_spec = functools.partial(
                        BaseCampaign._planned_fault_spec, c)
                create.return_value = c
                runner.run()
            kwargs = prov_cls.return_value.finalize.call_args.kwargs
        with open(os.path.join(temp_dir, "results", "c1", "injections.csv")) as f:
            rows = list(csv.DictReader(f))
    finally:
        os.chdir(cwd)
    return kwargs, rows


def test_full_run_counts_framework_rows_as_failed(finalized):
    kwargs, rows = finalized
    framework = sum(1 for r in rows if r["outcome"] not in SILICON_OUTCOMES)
    assert framework == 1
    assert kwargs["num_failed"] == framework
    assert kwargs["num_completed"] == len(rows) - framework


@pytest.mark.parametrize("outcome,message,failed", [
    ("unknown", None, 1),
    ("infrastructure_failure", None, 1),
    ("masked", "teardown: simulator exited with status 1 after fim_exit", 0),
])
def test_single_index_uses_the_same_predicate(mock_config_path, temp_dir,  # noqa: F811
                                              outcome, message, failed):
    from tests.test_run_campaign import _single_index_campaign
    out = os.path.join(temp_dir, "campaign")
    os.makedirs(out)
    result = InjectionResult(1, 100, "register", "x10", 1, 2, 0)
    result.error_message = message
    runner = CampaignRunner(mock_config_path)
    runner._create_campaign = Mock(return_value=_single_index_campaign(out, result))
    runner._pass_run_flags = Mock()
    runner._adopt_golden_binding = Mock()
    runner._record_artifacts = Mock()
    runner._load_golden_data = Mock()

    def classify(results):
        results[0].outcome = outcome

    runner._classify_outcomes = classify
    with patch("fim.scripts.run_campaign.CampaignProvenance") as prov_cls:
        prov_cls.return_value.save.return_value = "abc"
        runner.run_single_index(0)
    kwargs = prov_cls.return_value.finalize.call_args.kwargs
    assert kwargs["num_failed"] == failed
    assert kwargs["num_completed"] == 1 - failed
