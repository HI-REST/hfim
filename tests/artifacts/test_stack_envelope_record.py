# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The stack envelope is a child of the Golden, not part of its key.

A `.stack-live` campaign in icount or timer mode draws from the deepest sp of
the program, which only sp probes measure exactly. Those probes run in a pass
of their own, and its result is published under the Golden as an Envelope,
the way a Checkpoint is. Every campaign of one binary and execution setup,
`.stack-live` or not, therefore binds the same Golden: `hfim sampling
combine` refuses zones of different Goldens, and with the envelope in the
Golden's key a `.stack-live` zone could never be combined with the others.
"""
import pytest

from fim.core.artifacts import EnvelopeRefused
from tests.artifacts.conftest import keys, kinds

STACK_LIVE = {"target_types": ["memory"], "section": ".stack-live", "injection_mode": "icount"}
DATA = {"target_types": ["memory"], "section": ".data", "injection_mode": "icount"}


def _golden(repo, svc, name, **changes):
    repo.campaign(name, **changes)
    return dict(keys(svc, repo, name))["golden"]


def _fingerprints(svc, repo, name, kind="golden"):
    record = svc.record(kind, repo.request(name))
    return {(fp.category, fp.name): fp.value for fp in record.fingerprints}


def test_a_stack_live_campaign_shares_the_golden_of_the_other_zones(repo, svc):
    plain = _golden(repo, svc, "plain", **DATA)
    regs = _golden(repo, svc, "regs", target_types=["register"], injection_mode="icount")
    live = _golden(repo, svc, "live", **STACK_LIVE)
    assert live == plain == regs
    assert ("measurement", "stack_envelope") not in _fingerprints(svc, repo, "live")


def test_the_envelope_names_its_golden_and_its_method(repo, svc):
    repo.campaign("live", **STACK_LIVE)
    req = repo.request("live")
    envelope = svc.record("envelope", req)
    assert envelope.artifact_kind == "envelope"
    assert envelope.parent_key == svc.record("golden", req).key
    fps = _fingerprints(svc, repo, "live", kind="envelope")
    assert fps[("measurement", "stack_envelope")] == "sp-write-probes"
    assert ("measurement", "envelope_version") in fps


def test_campaigns_that_do_not_need_it_have_no_envelope(repo, svc):
    repo.campaign("data", **DATA)
    with pytest.raises(ValueError):
        svc.record("envelope", repo.request("data"))
    # breakpoint mode reads sp live at the stop.
    repo.campaign("bp_live", target_types=["memory"], section=".stack-live",
                  injection_mode="breakpoint")
    with pytest.raises(ValueError):
        svc.record("envelope", repo.request("bp_live"))
    # `hfim golden --sp-envelope` asks for it anyway.
    forced = svc.record("envelope!", repo.request("data"))
    assert forced.key == _envelope_key_of_live(repo, svc)


def _envelope_key_of_live(repo, svc):
    repo.campaign("live", **STACK_LIVE)
    return svc.record("envelope", repo.request("live")).key


def test_plan_measures_the_envelope_once_under_the_shared_golden(repo, svc):
    repo.campaign("data", **DATA)
    repo.build(svc, "data")
    gdir = repo.measure(svc, "data")
    repo.campaign("live", **STACK_LIVE)
    assert kinds(svc, repo, "live") == {"build": "reuse", "golden": "reuse",
                                        "envelope": "measure_envelope"}
    # `hfim run` prints every action of the plan.
    assert svc.plan(repo.request("live")).action("envelope").line().startswith(
        "measure the stack Envelope")
    req = repo.request("live")
    envelope = svc.record("envelope", req)
    edir = svc.store.publish_envelope(
        "zephyr_pi", gdir.name, envelope,
        lambda d: (d / "envelope.json").write_text('{"stack_sp_min": 1}'))
    assert edir == gdir / "envelopes" / envelope.key
    assert kinds(svc, repo, "live") == {"build": "reuse", "golden": "reuse", "envelope": "reuse"}
    assert svc.verify_envelope(req, gdir.name) == edir
    # The data campaign still plans only build and golden.
    assert kinds(svc, repo, "data") == {"build": "reuse", "golden": "reuse"}


def test_a_missing_envelope_is_refused_not_read_from_elsewhere(repo, svc):
    repo.campaign("live", **STACK_LIVE)
    repo.build(svc, "live")
    gdir = repo.measure(svc, "live")
    with pytest.raises(EnvelopeRefused):
        svc.verify_envelope(repo.request("live"), gdir.name)
    assert kinds(svc, repo, "live", allow_golden=False)["envelope"] == "refuse"


def test_an_envelope_needs_its_published_golden(repo, svc):
    repo.campaign("live", **STACK_LIVE)
    repo.build(svc, "live")
    envelope = svc.record("envelope", repo.request("live"))
    with pytest.raises(FileNotFoundError):
        svc.store.publish_envelope("zephyr_pi", envelope.parent_key, envelope, lambda d: None)
