# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hfim-sim-rtl manifest, read by the code every campaign uses."""
import pytest

from fim import __version__
from fim.core.simulator_manifest import (SimulatorManifestError, core_in_range,
                                         load_manifest, resolve_simulator)

from tests.rtl_support import package_checkout


def test_the_manifest_loads_and_fits_this_core():
    data = load_manifest(package_checkout() / "manifest.yaml")
    assert data["name"] == "hfim-sim-rtl"
    assert data["backends"] == ["rtl"]
    assert core_in_range(data["core"], __version__)


def test_a_campaign_resolves_the_docker_form(monkeypatch):
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    path = package_checkout() / "manifest.yaml"
    data = load_manifest(path)
    sim = resolve_simulator({"simulator": f"rtl@{data['version']}",
                             "simulator_manifest": str(path),
                             "simulator_backend": "rtl"}, __version__)
    assert sim.name == "hfim-sim-rtl" and sim.form == "docker"
    assert sim.drives("rtl") and not sim.drives("qemu")
    assert sim.image == f"hfim-sim-rtl:{data['version']}"
    assert sim.binary("riscv32") == "/opt/hfim-rtl/bin/hfim-rtl-picorv32"
    assert sim.cpus("riscv32") == ["picorv32"]
    assert sim.boards == ["hfim-rtl-picorv32"]


def _config(**over):
    path = package_checkout() / "manifest.yaml"
    data = load_manifest(path)
    return dict({"simulator": f"rtl@{data['version']}", "simulator_manifest": str(path),
                 "simulator_backend": "rtl"}, **over)


def test_a_server_account_resolves_the_docker_form(monkeypatch):
    """Every Server account runs with HFIM_RUNTIME=native; the package ships
    no native form, so its campaign runs in docker there too."""
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    sim = resolve_simulator(_config(), __version__)
    assert sim.form == "docker" and sim.image.startswith("hfim-sim-rtl:")


def test_a_campaign_that_asks_for_native_is_refused(monkeypatch):
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    with pytest.raises(SimulatorManifestError, match="no 'native' runtime form"):
        resolve_simulator(_config(runtime="native"), __version__)
