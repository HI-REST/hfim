# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The classification View.

The campaign and the campaign runner take the detection string, comparison
mode, crash patterns, observables, state capture function, completion
patterns and register dump switch from a ClassifierSpec and read none of
those keys. The golden half of the same rules is GoldenSpec; the two share
the completion default and the witness-only filter. The behaviour is
covered by the classifier, observable and record_at_injection tests.
"""
import dataclasses

from fim.core.classifier_view import ClassifierSpec, classifier_spec
from fim.core.configuration import schema
from fim.core.golden_view import golden_spec
from tests.configuration import inventory

KEYS = {"detection_string", "comparison_mode", "crash_patterns", "observable_outputs",
        "state_capture_function", "completion_patterns"}
CONSUMERS = ("fim/campaigns/base_campaign.py", "fim/scripts/run_campaign.py")


def test_the_campaign_and_runner_read_no_classification_key():
    # run_campaign writes detection_string into the campaign metadata, a
    # Record; the Records are built from the resolved configuration.
    rows = [r for r in inventory.scan() if r[0] in CONSUMERS and r[2] in KEYS
            and r != ("fim/scripts/run_campaign.py", "key", "detection_string")]
    assert not rows, rows


def test_every_field_is_a_setting():
    names = {f.name for f in dataclasses.fields(ClassifierSpec)}
    assert names - {"save_register_dump"} <= set(schema.BY_KEY)


def test_crash_patterns_take_one_string_or_a_list():
    assert classifier_spec({"crash_patterns": "PANIC"}).crash_patterns == ("PANIC",)
    assert classifier_spec({"crash_patterns": ["a", "b"]}).crash_patterns == ("a", "b")
    assert classifier_spec({}).crash_patterns is None


def test_tolerances_apply_under_tolerance_comparison_only():
    variables = [{"name": "x", "tolerance": "0.5"}, {"name": "y"}]
    tol = classifier_spec({"observable_outputs": {"comparison": "tolerance", "variables": variables}})
    exact = classifier_spec({"observable_outputs": {"comparison": "exact", "variables": variables}})
    assert tol.tolerances() == {"x": 0.5}
    assert exact.tolerances() == {}


def test_one_completion_default_for_golden_and_campaign():
    config = {"observable_outputs": {"variables": [{"name": "r"}]}, "detection_string": "DMR"}
    assert (classifier_spec(config).campaign_completion_patterns()
            == golden_spec(config).golden_completion_patterns(fim_exit_known=False)
            == ["DMR", "VERIFICATION PASSED"])
    assert classifier_spec({}).campaign_completion_patterns() is None
    assert classifier_spec({"completion_patterns": ["OK"]}).campaign_completion_patterns() == ["OK"]


def test_witnesses_and_compared_variables():
    obs = {"record_at_injection": True,
           "variables": [{"name": "r"}, {"name": "w", "compare": False}]}
    spec = classifier_spec({"observable_outputs": obs})
    assert spec.record_at_injection and spec.observes
    assert [v["name"] for v in spec.variables()] == ["r", "w"]
    assert [v["name"] for v in spec.compared_variables()] == ["r"]
    assert classifier_spec({"comparison_mode": "strict"}).strict
