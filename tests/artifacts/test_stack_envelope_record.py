# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A campaign that draws from the sp envelope gets a Golden that measured it.

`section` is an Injection Plan Setting and never moves the Golden, but a
`.stack-live` campaign in icount or timer mode needs a Golden taken with
the sp probes. That Golden is a different one, so its Record differs, and
every other campaign keeps sharing the Golden without probes.
"""
from tests.artifacts.conftest import keys

STACK_LIVE = {"target_types": ["memory"], "section": ".stack-live", "injection_mode": "icount"}


def _golden(repo, svc, name, **changes):
    repo.campaign(name, **changes)
    return dict(keys(svc, repo, name))["golden"]


def _fingerprints(svc, repo, name):
    record = svc.record("golden", repo.request(name))
    return {(fp.category, fp.name): fp.value for fp in record.fingerprints}


def test_a_stack_live_icount_campaign_has_its_own_golden(repo, svc):
    plain = _golden(repo, svc, "plain", target_types=["memory"], section=".data",
                    injection_mode="icount")
    live = _golden(repo, svc, "live", **STACK_LIVE)
    assert live != plain
    fps = _fingerprints(svc, repo, "live")
    assert fps[("measurement", "stack_envelope")] == "sp-write-probes"


def test_campaigns_that_do_not_need_it_share_one_golden(repo, svc):
    data = _golden(repo, svc, "data", target_types=["memory"], section=".data",
                   injection_mode="icount")
    bss = _golden(repo, svc, "bss", target_types=["memory"], section=".bss",
                  injection_mode="icount")
    assert data == bss
    # breakpoint mode reads sp live (injection_mode is itself an Execution
    # Setup Setting, so compare within the mode).
    bp_live = _golden(repo, svc, "bp_live", target_types=["memory"],
                      section=".stack-live", injection_mode="breakpoint")
    bp_data = _golden(repo, svc, "bp_data", target_types=["memory"],
                      section=".data", injection_mode="breakpoint")
    assert bp_live == bp_data
    assert ("measurement", "stack_envelope") not in _fingerprints(svc, repo, "data")
