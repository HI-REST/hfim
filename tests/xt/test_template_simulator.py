# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Campaigns follow the template's simulator.

A campaign without `simulator:` takes the pin in the template's hfim.yaml. A campaign that names
another backend is refused, since the template's boot layer is built for
its own; another package or version of the same backend runs as stated,
with a warning. Every run says what it boots and who chose it.
"""
import warnings
from unittest.mock import patch

import pytest
import yaml

from fim.core.configuration.resolver import resolve
from fim.utils.config import ConfigValidationError
from tests.xt.test_package_backend import _register


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    r = RealRepo(tmp_path, monkeypatch, kind="sdk")
    r.manifest["backends"] = ["qemu"]
    r.manifest["description"] = "upstream QEMU 9.2.3, virt machine, generic RV64 CPU"
    r.manifest["archs"] = {"riscv64": {"machine": "virt", "cpu": "rv64",
                                       "cpus": ["rv64", "thead-c906"]}}
    r.write_manifest()
    r.template["simulator"] = "hfim-sim-qemu@9.2.3"
    r.write_template()
    return r


def _resolve(repo, name="c", **campaign):
    repo.campaign(name, **campaign)
    return resolve(str(repo.path(name)))


def test_a_campaign_without_simulator_takes_the_templates_pin(repo):
    config = _resolve(repo, simulator=None)
    assert config["simulator"] == "hfim-sim-qemu@9.2.3"
    origin = config.origins["simulator"]
    assert origin.source == "template manifest" and origin.where.endswith("hfim.yaml")


def test_a_campaign_that_states_the_same_pin_is_quiet(repo):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        config = _resolve(repo, simulator="hfim-sim-qemu@9.2.3")
    assert config["simulator"] == "hfim-sim-qemu@9.2.3"


def test_another_backend_is_refused(repo):
    _register(repo.home, "hfim-sim-gem5", "23.0.2", ["gem5", "gem5-ruby"])
    with pytest.raises(ConfigValidationError, match="boot layer") as e:
        _resolve(repo, simulator="hfim-sim-gem5@23.0.2")
    assert "Delete simulator:" in str(e.value)


def test_another_version_of_the_backend_runs_with_a_warning(repo):
    _register(repo.home, "hfim-sim-qemu", "9.2.2", ["qemu"])
    with pytest.warns(UserWarning, match="Delete simulator: from the campaign") as w:
        config = _resolve(repo, simulator="hfim-sim-qemu@9.2.2")
    assert config["simulator"] == "hfim-sim-qemu@9.2.2"
    assert "hfim-sim-qemu@9.2.3" in str(w[0].message)
    assert config.get("_template_simulator") == "hfim-sim-qemu@9.2.3"


def test_a_template_pin_that_is_not_installed_still_warns(repo):
    repo.template["simulator"] = "hfim-sim-qemu-xuantie@9.0.0"
    repo.write_template()
    with pytest.warns(UserWarning, match="hfim-sim-qemu-xuantie@9.0.0"):
        config = _resolve(repo, simulator="hfim-sim-qemu@9.2.3")
    assert config["simulator"] == "hfim-sim-qemu@9.2.3"


# -- what runs, said at the start --------------------------------------------------

def test_the_start_line_names_the_package_and_who_pinned_it(repo):
    from fim.cli import _what_runs
    lines = _what_runs(_resolve(repo, simulator=None, qemu_machine=None))
    assert lines[0] == ("simulator: hfim-sim-qemu@9.2.3 (docker), pinned by the template's "
                        "hfim.yaml: upstream QEMU 9.2.3, virt machine, generic RV64 CPU")
    assert lines[1] == "machine: virt, cpu rv64 (asked for by the simulator package's default)"


def test_the_start_line_names_the_board_cpu(repo):
    from fim.cli import _what_runs
    repo.board.setdefault("emulation", {})["qemu_cpu"] = "thead-c906"
    repo.write_board()
    lines = _what_runs(_resolve(repo, simulator="hfim-sim-qemu@9.2.3", qemu_machine=None))
    assert "pinned by the campaign" in lines[0]
    assert lines[1] == "machine: virt, cpu thead-c906 (asked for by board.yaml (emulation.qemu_cpu))"


def test_a_run_says_when_nothing_is_pinned(tmp_path, monkeypatch):
    from fim.cli import _what_runs
    from fim.campaigns.campaign_view import campaign_spec  # noqa: F401
    assert _what_runs({"benchmark": "app"})[0].startswith("simulator: none pinned")


def test_a_hardware_run_names_its_probe_not_a_qemu():
    from fim.cli import _what_runs
    assert _what_runs({"benchmark": "app", "simulator_backend": "hardware",
                       "probe": "hfim-probe-openocd-mpfs@0.12.0"}) == [
        "hardware: the board, through the probe hfim-probe-openocd-mpfs@0.12.0"]
    assert "QEMU" not in _what_runs({"benchmark": "app", "simulator_backend": "gem5"})[0]


# -- provenance -----------------------------------------------------------------

@patch("fim.campaigns.base_campaign.QEMUController")
@patch("fim.campaigns.base_campaign.GDBController")
@patch("fim.campaigns.base_campaign.CheckpointManager")
def test_provenance_records_the_machine_and_the_cpu(_c, _g, _q, tmp_path, monkeypatch):
    from tests.xt.test_package_backend import _campaign
    home = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    monkeypatch.chdir(tmp_path)
    archs = {"riscv64": {"machine": "virt", "cpu": "c906fdv", "cpus": ["c906fdv", "rv64"]}}
    _register(home, "acme-emu", "1.0.0", ["qemu"], archs=archs)
    board = tmp_path / "boards" / "board.yaml"
    board.parent.mkdir()
    board.write_text(yaml.safe_dump({"emulation": {"qemu_cpu": "rv64"}}))
    campaign = _campaign(tmp_path, "acme-emu@1.0.0", board_spec=str(board))
    campaign.setup()
    rs = campaign.resolved_simulator
    assert (rs["machine"], rs["cpu"], rs["cpu_from"]) == (
        "virt", "rv64", "board.yaml (emulation.qemu_cpu)")
