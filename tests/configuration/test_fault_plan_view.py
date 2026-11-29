# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The fault plan View.

The faultlist builder, the injection point selector and the register,
memory and cache campaigns act on campaign.fault_plan and read no key.
bit_width had three defaults in three readers; it has one rule now
(derived_bit_width). include_int / include_floats with an explicit register
list warn and are dropped by the Resolver.
"""
import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from fim.campaigns.fault_plan import FaultPlan, fault_plan
from fim.core.configuration import schema
from tests.configuration import inventory

ROOT = Path(__file__).resolve().parents[2]
MODULES = ["fim/campaigns/faultlist_builder.py", "fim/campaigns/injection_point_selector.py",
           "fim/campaigns/register_campaign.py", "fim/campaigns/memory_campaign.py",
           "fim/campaigns/cache_campaign.py"]


def test_the_fault_plan_modules_read_no_key():
    rows = [r for r in inventory.scan() if r[0] in MODULES and r[1] in ("key", "write", "alias")]
    assert not rows, rows


def test_every_field_is_a_setting_and_is_used():
    used = "\n".join((ROOT / m).read_text() for m in MODULES)
    for f in dataclasses.fields(FaultPlan):
        if f.name == "bit_width_stated":
            continue
        assert f.name in schema.BY_KEY, f.name
        assert re.search(r"(_plan|fault_plan)\.%s\b" % f.name, used), f.name


@pytest.mark.parametrize("config,width", [
    ({"target_types": ["register"]}, 64),
    ({"target_types": ["memory"], "memory_access_size": 4}, 32),
    ({"target_types": ["memory"]}, 8),
    ({"target_types": ["register"], "bit_width": 16}, 16),
])
def test_one_bit_width_rule(config, width):
    assert fault_plan(config).bit_width == width


def test_include_flags_with_an_explicit_list_warn_and_drop(tmp_path, monkeypatch):
    from fim.utils.config import load_config
    monkeypatch.chdir(tmp_path)
    (tmp_path / "c.yaml").write_text(yaml.safe_dump({
        "benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
        "target_registers": ["a0"], "include_floats": True, "fault_model": "single_bit_flip",
        "timeout": 10}))
    with pytest.warns(UserWarning, match="only apply to auto register selection"):
        config = load_config(str(tmp_path / "c.yaml"))
    assert "include_floats" not in config
