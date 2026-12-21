# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hfim-sim-rtl manifest, read by the code every campaign uses."""
import pytest
import yaml

from fim import __version__
from fim.core.simulator_manifest import (SimulatorManifestError, core_in_range,
                                         load_manifest, resolve_simulator)

from tests.rtl_support import package_checkout, unset_root


def test_the_manifest_loads_and_fits_this_core():
    data = load_manifest(package_checkout() / "manifest.yaml")
    assert data["name"] == "hfim-sim-rtl"
    assert data["backends"] == ["rtl"]
    assert core_in_range(data["core"], __version__)


def test_a_campaign_resolves_the_docker_form(monkeypatch):
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    unset_root(monkeypatch)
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
    assert sim.boards[0] == "hfim-rtl-picorv32"
    if "riscv64" in sim.archs:  # 0.4.0: openC906
        assert sim.boards == ["hfim-rtl-picorv32", "hfim-rtl-c906"]
        assert sim.binary("riscv64") == "/opt/hfim-rtl/bin/hfim-rtl-c906"
        assert sim.cpus("riscv64") == ["c906"]
        assert sim.archs["riscv64"]["machine"] == "hfim-rtl-c906"


def _config(path=None, **over):
    path = path or package_checkout() / "manifest.yaml"
    data = load_manifest(path)
    return dict({"simulator": f"rtl@{data['version']}", "simulator_manifest": str(path),
                 "simulator_backend": "rtl"}, **over)


def _installed(tmp_path, native=True):
    """The manifest as `hfim sim install` registers it: the native prefix
    written in (native), or the native form dropped (a docker-only release,
    0.1.0)."""
    text = (package_checkout() / "manifest.yaml").read_text()
    if native:
        text = text.replace("${HFIM_SIM_RTL}", str(tmp_path / "prefix"))
    data = yaml.safe_load(text)
    if not native:
        del data["runtime"]["native"]
        text = yaml.safe_dump(data)
    path = tmp_path / "manifest.yaml"
    path.write_text(text)
    return path


def test_a_server_account_resolves_the_native_form(monkeypatch, tmp_path):
    """Every Server account runs with HFIM_RUNTIME=native: the native
    install's testbench, and the target list under its prefix."""
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    unset_root(monkeypatch)
    sim = resolve_simulator(_config(_installed(tmp_path)), __version__)
    assert sim.form == "native" and sim.image is None
    assert sim.root == str(tmp_path / "prefix")
    assert sim.binary("riscv32") == str(tmp_path / "prefix" / "bin" / "hfim-rtl-picorv32")
    assert sim.archs["riscv32"]["targets"] == "share/picorv32/targets.json"


def test_a_server_account_runs_a_docker_only_release_in_docker(monkeypatch, tmp_path):
    """A release without a native form (0.1.0) runs in docker there too."""
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    sim = resolve_simulator(_config(_installed(tmp_path, native=False)), __version__)
    assert sim.form == "docker" and sim.image.startswith("hfim-sim-rtl:")


def test_a_campaign_that_asks_for_native_on_a_docker_only_release_is_refused(monkeypatch,
                                                                            tmp_path):
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    with pytest.raises(SimulatorManifestError, match="no 'native' runtime form"):
        resolve_simulator(_config(_installed(tmp_path, native=False), runtime="native"),
                          __version__)
