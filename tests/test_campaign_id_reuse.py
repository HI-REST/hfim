# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A full run refuses a campaign ID whose results directory already holds
a run, instead of writing over it and keeping the earlier run's files."""

import os
from unittest.mock import Mock, patch

import pytest

from fim.scripts.run_campaign import CampaignRunner, CampaignRunnerError

from tests.test_run_campaign import mock_config_path, temp_dir  # noqa: F401


def _runner(config_path, out_dir):
    runner = CampaignRunner(config_path)
    c = Mock()
    c.campaign_id = "c1"
    c.output_dir = out_dir
    c.setup.side_effect = lambda: os.makedirs(out_dir, exist_ok=True)
    runner._create_campaign = Mock(return_value=c)
    return runner, c


def test_full_run_refuses_an_occupied_campaign_id(mock_config_path, temp_dir):  # noqa: F811
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        out = os.path.join(temp_dir, "results", "c1")
        old = os.path.join(out, "injections", "0002")
        os.makedirs(old)
        with open(os.path.join(old, "uart.txt"), "w") as f:
            f.write("earlier run\n")
        runner, c = _runner(mock_config_path, out)
        with pytest.raises(CampaignRunnerError, match="already holds"):
            runner.run(shared_campaign_id="c1")
        c.setup.assert_not_called()
        # The earlier run is untouched.
        with open(os.path.join(old, "uart.txt")) as f:
            assert f.read() == "earlier run\n"
    finally:
        os.chdir(cwd)


def test_full_run_accepts_a_prepared_empty_tree(mock_config_path, temp_dir):  # noqa: F811
    """A server creates results/<id>/injections/ before the run starts."""
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        out = os.path.join(temp_dir, "results", "c1")
        os.makedirs(os.path.join(out, "injections"))
        runner, c = _runner(mock_config_path, out)
        c.setup.side_effect = RuntimeError("stop after the check")
        with pytest.raises(CampaignRunnerError, match="stop after the check"):
            runner.run(shared_campaign_id="c1")
        c.setup.assert_called_once()
    finally:
        os.chdir(cwd)
