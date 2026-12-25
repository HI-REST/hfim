# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The templates users start from, as they are, against this hfim.

HFIM_TEMPLATES_DIR is a directory with the hfim-template-* checkouts to
release with. Every campaign must resolve, and the simulator version the
template pins must be one this hfim accepts for it: hfim 1.26.0 went out
while the gem5 template still pinned a package whose memory campaigns it
refuses."""

import os
import shutil
import warnings
from pathlib import Path

import pytest
import yaml

import fim
from fim.campaigns.memory_campaign import FAULT_SIZE_SINCE
from fim.core.simulator_manifest import core_in_range

pytestmark = pytest.mark.maintainer

WHERE = os.environ.get("HFIM_TEMPLATES_DIR")
TEMPLATES = sorted(Path(WHERE).glob("hfim-template-*")) if WHERE else []
CAMPAIGNS = [c for t in TEMPLATES for c in sorted((t / "campaigns").rglob("*.yaml"))]


def _included() -> set:
    """The files other campaigns include: no campaigns of their own."""
    out = set()
    for c in CAMPAIGNS:
        named = (yaml.safe_load(c.read_text()) or {}).get("include") or []
        out |= {(c.parent / n).resolve() for n in ([named] if isinstance(named, str) else named)}
    return out


CAMPAIGNS = [c for c in CAMPAIGNS if c.resolve() not in _included()]


def _name(path: Path) -> str:
    return str(path.relative_to(WHERE)) if WHERE else str(path)


def test_the_templates_are_there():
    if not WHERE:
        pytest.skip("HFIM_TEMPLATES_DIR names no directory of template checkouts")
    assert TEMPLATES and CAMPAIGNS, WHERE


@pytest.mark.parametrize("template", TEMPLATES, ids=_name)
def test_the_template_accepts_this_hfim(template):
    core = yaml.safe_load((template / "hfim.yaml").read_text())["core"]
    assert core_in_range(str(core), fim.__version__), core


@pytest.mark.parametrize("campaign", CAMPAIGNS, ids=_name)
def test_the_campaign_resolves_on_the_pinned_package(campaign, tmp_path):
    from fim.campaigns.campaign_view import campaign_spec
    from fim.utils.config import expand_batch, is_batch_config, load_config
    raw = yaml.safe_load(campaign.read_text())
    paths = [campaign]
    if is_batch_config(raw):
        # Each entry as a campaign file beside the batch, in a copy.
        template = next(t for t in TEMPLATES if t in campaign.parents)
        copy = tmp_path / template.name
        shutil.copytree(template, copy)
        beside = (copy / campaign.relative_to(template)).parent
        paths = []
        for n, entry in enumerate(expand_batch(raw, str(beside))):
            paths.append(beside / f"entry-{n}.yaml")
            paths[-1].write_text(yaml.safe_dump(entry))
        assert paths
    for path in paths:
        with warnings.catch_warnings():
            warnings.simplefilter("error", UserWarning)
            spec = campaign_spec(load_config(str(path)))
        package, _, version = str(spec.simulator or "").partition("@")
        if package == "hfim-sim-gem5" and spec.fault_target == "memory":
            assert core_in_range(f">={FAULT_SIZE_SINCE}", version), (
                f"{version} cannot run this memory campaign")
