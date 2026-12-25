# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""docs/developers/internals.md lists the rules of OutcomeClassifier.classify
in the order the code applies them (it put the crash patterns and the timeout
before the infrastructure markers)."""

import re
from pathlib import Path

from fim.analysis.classifier import OutcomeClassifier
from fim.core.injection_integrity import REJECTION_PREFIX

PAGE = Path(__file__).resolve().parents[1] / "docs" / "developers" / "internals.md"

# The evidence of each rule and words of its line in the page, in the order of the code.
RULES = [
    ("integrity check rejected", {"error_message": f"{REJECTION_PREFIX}: another mask"}),
    ("infrastructure marker", {"error_message": "failed to connect gdb"}),
    ("`crash_patterns` string", {"output": "KERNEL OOPS\n"}),
    ("timed out", {"timed_out": True}),
    ("controller's crash verdict", {"crashed": True}),
    ("Exit code 1", {"exit_code": 1}),
]


def _classify(evidence):
    base = {"timed_out": False, "crashed": False, "output": "ok", "error_message": None, "exit_code": 0}
    return OutcomeClassifier(crash_patterns=["KERNEL OOPS"], golden_output="ok").classify(
        **{**base, **evidence}).value


def test_the_page_lists_the_rules_as_the_code_applies_them():
    section = PAGE.read_text().split("## Classification", 1)[1].split("The crash verdict is made once", 1)[0]
    listed = re.findall(r"^\d+\. (.*)$", section, re.M)
    for line, (words, evidence) in zip(listed, RULES):
        assert words in line, f"expected the rule {words!r}, the page has: {line}"
        assert f": `{_classify(evidence)}`" in line
    assert "observable_outputs" in listed[len(RULES)] and len(listed) == len(RULES) + 2


def test_each_rule_wins_over_every_later_one():
    for i, (words, evidence) in enumerate(RULES):
        later = {}
        for _, other in reversed(RULES[i:]):       # the earlier rule's evidence is kept
            later.update(other)
        assert _classify(later) == _classify(evidence), words
