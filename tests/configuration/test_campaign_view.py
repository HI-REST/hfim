# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The campaign View.

base_campaign and run_campaign take the campaign's identity and run
settings from a CampaignSpec (fim/campaigns/campaign_view.py), alongside
the other Views, and read no configuration key. The behaviour is covered by
the campaign and runner tests that drive these paths.
"""
import dataclasses

from fim.campaigns.campaign_view import CampaignSpec, campaign_spec
from fim.core.configuration import schema
from tests.configuration import inventory

CONSUMERS = ("fim/campaigns/base_campaign.py", "fim/scripts/run_campaign.py")


def test_the_campaign_and_runner_read_no_key():
    rows = [r for r in inventory.scan() if r[0] in CONSUMERS
            and r[1] in ("key", "write", "alias", "copy")]
    assert not rows, rows


def test_every_field_is_a_setting():
    derived = {"checkpoint_stated", "included_files", "template_simulator"}
    names = {f.name for f in dataclasses.fields(CampaignSpec)}
    assert names - derived <= set(schema.BY_KEY)


def test_the_bare_dict_defaults():
    spec = campaign_spec({})
    assert spec.backend == "qemu" and spec.num_workers == 1 and spec.num_cores == 1
    assert spec.gdb_port == 0 and spec.qmp_port == 0 and spec.campaign_label == ""
    assert spec.mcpat_binary == "mcpat" and not spec.checkpoint_stated
    assert campaign_spec({"checkpoint": {"anchor": "main"}}).checkpoint_stated
