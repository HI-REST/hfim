# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The resolved configuration is read-only, and what a run learns lives in
its RunContext.

No code writes into the loaded configuration: not an allocated port over
gdb_port, the derived seconds over `timeout: auto`, the Golden binding over
golden_dir, nor timer over a gem5 campaign's injection_mode (after the
Records hashed icount). `--workers` reaches the campaign's own
configuration, not only the runner's copy, so a gem5 campaign sees it.
"""

import copy
import json
import pickle

import pytest
import yaml

from fim.core.configuration.frozen import FrozenConfig, ReadOnlyConfigError, with_changes
from fim.utils.config import ConfigValidationError, load_config

BASE = {"benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
        "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": "auto"}


def _write(tmp_path, **changes):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({**BASE, **changes}))
    return str(path)


@pytest.fixture(autouse=True)
def _here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_the_loaded_configuration_refuses_every_write(tmp_path):
    config = load_config(_write(tmp_path))
    assert isinstance(config, FrozenConfig)
    for write in (lambda c: c.__setitem__("timeout", 30), lambda c: c.update(seed=2),
                  lambda c: c.pop("seed"), lambda c: c.setdefault("x", 1),
                  lambda c: c.__delitem__("seed"), lambda c: c.clear(),
                  lambda c: c["results"].__setitem__("save_uart_output", False)):
        with pytest.raises(ReadOnlyConfigError, match="read-only"):
            write(config)


def test_a_copy_is_the_consumers_own(tmp_path):
    config = load_config(_write(tmp_path))
    for mine in (config.copy(), copy.deepcopy(config), pickle.loads(pickle.dumps(config.copy()))):
        mine["timeout"] = 30
        mine["results"]["save_uart_output"] = False
    assert config["timeout"] == "auto" and config["results"]["save_uart_output"] is True
    assert yaml.safe_load(yaml.safe_dump(config))["seed"] == 1
    assert json.loads(json.dumps(config))["seed"] == 1
    assert pickle.loads(pickle.dumps(config)) == config


def test_with_changes_makes_a_new_configuration(tmp_path):
    config = load_config(_write(tmp_path))
    other = with_changes(config, seed=9, drop=("timeout",))
    assert other["seed"] == 9 and "timeout" not in other and config["seed"] == 1


def test_a_campaign_keeps_run_facts_out_of_its_configuration(tmp_path):
    from fim.campaigns.register_campaign import RegisterCampaign
    campaign = RegisterCampaign(_write(tmp_path, golden_dir="g"))
    campaign.golden_execution_time = 40.0
    campaign._resolve_auto_timeout()
    assert campaign.config["timeout"] == "auto"
    assert campaign._timeout_s() == 60.0
    campaign.run_context.golden_dir = str(tmp_path / "golden" / "app" / "k")
    assert campaign._golden_dir().endswith("/k") and campaign.config["golden_dir"] == str(tmp_path / "g")


@pytest.mark.parametrize("backend", ["gem5", "gem5-ruby", "hardware"])
def test_a_backend_without_icount_derives_timer(tmp_path, backend):
    assert load_config(_write(tmp_path, simulator_backend=backend))["injection_mode"] == "timer"
    with pytest.raises(ConfigValidationError, match="icount needs the QEMU icount plugin"):
        load_config(_write(tmp_path, simulator_backend=backend, injection_mode="icount"))


def test_qemu_keeps_icount(tmp_path):
    assert load_config(_write(tmp_path))["injection_mode"] == "icount"


def test_the_cache_sweep_is_derived_by_the_loader(tmp_path):
    config = load_config(_write(tmp_path, simulator_backend="gem5", target_registers=None,
                                target_types=["cache_l1d", "cache_l2"]))
    assert config["cache_level_sweep"] == ["l1d", "l2"]


def test_workers_reaches_the_campaigns_own_configuration(tmp_path):
    """--workers is a Command Option: the runner and the campaign it creates
    load the file with it."""
    from fim.scripts.run_campaign import CampaignRunner
    runner = CampaignRunner(_write(tmp_path, num_workers=1), options={"num_workers": 4})
    assert runner.config["num_workers"] == 4
    assert runner._create_campaign().config["num_workers"] == 4


def test_a_setting_that_is_no_command_option_is_refused(tmp_path):
    with pytest.raises(ConfigValidationError, match="cannot be given as a command option"):
        load_config(_write(tmp_path), options={"seed": 3})


def test_lifecycle_is_normalized_by_the_loader(tmp_path):
    config = load_config(_write(tmp_path, coprocess={"injection": {"cmd": "python3 f.py {pty}"}}))
    assert config["serial_feeder_cmd"] == "python3 f.py {pty}"


def test_the_runner_adopts_the_campaigns_golden_binding(tmp_path):
    """The runner's copy of the binding is exercised with a real binding,
    so a rename cannot leave it reading the run() method."""
    from fim.campaigns.golden_gate import GoldenBinding
    from fim.scripts.run_campaign import CampaignRunner
    runner = CampaignRunner(_write(tmp_path))
    runner.campaign = runner._create_campaign()
    runner.campaign.golden_binding = GoldenBinding(
        golden_dir=tmp_path / "golden" / "app" / "k1", golden_key="k1", build=None, golden=None)
    runner.campaign.run_context.golden_dir = str(tmp_path / "golden" / "app" / "k1")
    runner.campaign.run_context.golden_key = "k1"
    runner._adopt_golden_binding()
    assert runner.run_context.golden_key == "k1"
    assert runner.run_context.golden_dir.endswith("k1")
