# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The server reads a campaign as the hfim core resolves it."""

import pytest

from hfim_server.campaign_config import injection_count, is_gem5, output_root, resolve_campaign

CAMPAIGN = ("benchmark: fibonacci\nseed: 1\nfault_model: single_bit_flip\n"
            "target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n")


def _repo(tmp_path, body):
    (tmp_path / "hfim.yaml").write_text("template: t\n")
    (tmp_path / "campaigns").mkdir()
    cfg = tmp_path / "campaigns" / "c.yaml"
    cfg.write_text(body)
    return cfg


def test_output_dir_is_where_the_workers_write(tmp_path):
    cfg = resolve_campaign(str(_repo(tmp_path, CAMPAIGN + "num_injections: 4\n")))
    assert output_root(cfg) == str((tmp_path / "results").resolve())
    assert injection_count(cfg) == 4 and not is_gem5(cfg)


def test_a_count_alias_is_refused_not_read(tmp_path):
    from fim.utils.config import ConfigValidationError
    with pytest.raises(ConfigValidationError, match="n_injections"):
        resolve_campaign(str(_repo(tmp_path, CAMPAIGN + "n_injections: 4\n")))


def test_gem5_campaign_is_seen_as_gem5(tmp_path):
    cfg = resolve_campaign(str(_repo(
        tmp_path, CAMPAIGN + "num_injections: 3\nsimulator_backend: gem5\n")))
    assert is_gem5(cfg)


def test_job_granularity_with_a_core_that_predates_the_capability_table(monkeypatch):
    """Core 1.18.2, which server/pyproject.toml still admits, defaults every
    backend its table does not name to Injection Jobs, while its
    run_single_index refuses all but QEMU. The Server schedules by what that
    core can run, not by its table. (Reported by the PR 13 review.)"""
    import fim.core as core
    from hfim_server.campaign_config import job_granularity
    old_table = {"gem5": "campaign", "gem5-ruby": "campaign", "ovp": "campaign"}

    def old_granularity(config):
        from fim.campaigns.campaign_view import campaign_spec
        return old_table.get(campaign_spec(config or {}).backend, "injections")
    monkeypatch.setattr(core, "JOB_GRANULARITY", old_table)
    monkeypatch.setattr(core, "job_granularity", old_granularity)
    assert job_granularity({"simulator_backend": "hardware"}) == "campaign"
    assert job_granularity({"simulator_backend": "gem5"}) == "campaign"
    assert job_granularity({"simulator_backend": "qemu"}) == "injections"
    assert job_granularity({}) == "injections"
