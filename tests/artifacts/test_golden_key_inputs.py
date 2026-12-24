# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What enters a Golden's key, and what must leave it where it is.

The plain campaigns below pin their keys as literals: a key that moves makes
every user measure that Golden again, so it moves only on purpose (a
measurement version, which the pins hold fixed, or a new Input).
"""
import pytest
import yaml

import fim.core.artifacts.records as records
import fim.core.artifacts.staleness as staleness
from fim.core.artifacts import PlanRequest
from fim.core.artifacts.adapters import service_for
from fim.core.artifacts.adapters.simulator import PackageSimulator
from fim.core.artifacts.hashing import ContentHasher
from fim.core.artifacts.inputs import LoadedCampaign, SimulatorRefused
from tests.artifacts.conftest import keys
from tests.artifacts.realrepo import _exe

# Computed on hfim 1.26.0 before the Inputs below were added.
PLAIN = {
    "qemu": "2ddc7b8d57b3cdfa",
    "gem5": "8a3ce3698a04de65",
    "rtl": "2d852979c0379bcd",
    "ovp": "ad505a08b3882716",
}


def _shapes(real, monkeypatch):
    """One plain campaign per backend, whose key depends on no path."""
    real.manifest["runtime"].pop("native")          # it names the install directory
    real.write_manifest()
    monkeypatch.setenv("FIM_GEM5_BINARY",
                       str(_exe(real.tmp / "gem5.opt", "#!/bin/sh\n# gem5 build 1\n")))
    for kind in ("rtl", "ovp"):
        package = real.home / "simulators" / f"hfim-sim-{kind}" / "1.0.0"
        package.mkdir(parents=True)
        (package / "manifest.yaml").write_text(yaml.safe_dump({
            "name": f"hfim-sim-{kind}", "version": "1.0.0", "core": ">=1.0,<2",
            "backends": [kind], "qemu_patches": ["sdhci-v4-sdma"], "runtime_default": "docker",
            "runtime": {"docker": {"image": f"hfim-sim-{kind}:1.0.0",
                                   "binary": {kind: "/opt/sim"}}}}))
    other = dict(num_cores=None, qemu_machine=None, injection_mode=None, simulator=None,
                 firmware_path=None, sd_image_path=None)
    real.campaign("qemu")
    real.campaign("gem5", **{**other, "simulator_backend": "gem5"})
    real.campaign("rtl", **{**other, "simulator_backend": "rtl",
                            "simulator": "hfim-sim-rtl@1.0.0"})
    real.campaign("ovp", **{**other, "simulator_backend": "ovp",
                            "simulator": "hfim-sim-ovp@1.0.0", "hang_icount_factor": 3.0})
    real.build("c")


@pytest.mark.parametrize("shape", sorted(PLAIN))
def test_the_key_of_a_plain_campaign_does_not_move(real, monkeypatch, shape):
    monkeypatch.setattr(staleness, "GEM5_OBSERVABLE_VERSION", 2)
    monkeypatch.setattr(records, "OVP_MEASUREMENT_VERSION", 6)
    monkeypatch.setattr(records, "RTL_MEASUREMENT_VERSION", 8)
    _shapes(real, monkeypatch)
    svc = service_for(real.path(shape), persist_cache=False)
    svc.measurement_version = 6
    assert svc.record("golden", PlanRequest(real.path(shape))).key == PLAIN[shape]


# -- the files a gem5 campaign names -----------------------------------------

@pytest.mark.parametrize("key", staleness.EXECUTION_SETUP_FILES)
def test_the_content_of_a_named_file_moves_the_golden(repo, svc, key):
    f = repo.write("sim/setup.cfg", "tCL 14\n")
    repo.campaign(**{key: str(f)})
    before = keys(svc, repo)
    assert f in svc.input_files(repo.request())
    f.write_text("tCL 22\n")
    after = keys(svc, repo)
    assert after["golden"] != before["golden"] and after["build"] == before["build"]
    f.write_text("tCL 14\n")
    assert keys(svc, repo) == before


@pytest.mark.parametrize("key", staleness.EXECUTION_SETUP_FILES)
def test_a_file_only_the_image_has_enters_by_path(repo, svc, key):
    repo.campaign(**{key: "/opt/gem5/configs/in-the-image.py"})
    record = svc.record("golden", repo.request())
    assert record.value_of("execution_setup", key) == '"/opt/gem5/configs/in-the-image.py"'
    assert not [f for f in record.fingerprints if f.category == "execution_setup_file"]


def test_a_named_file_outside_the_repository_is_not_an_input_file(repo, svc, tmp_path):
    """A Server Submission refuses an Input file it cannot send; a script of
    the machine's own gem5 checkout is keyed and not sent."""
    script = tmp_path / "gem5-checkout" / "fim_golden.py"
    script.parent.mkdir()
    script.write_text("# 1\n")
    repo.campaign(golden_config=str(script))
    before = keys(svc, repo)["golden"]
    assert script not in svc.input_files(repo.request())
    script.write_text("# another\n")
    assert keys(svc, repo)["golden"] != before


def test_an_array_of_arrays_is_measured_again(repo, svc):
    """Its extent was its first dimension's only."""
    def key(type_, **kw):
        repo.campaign(observable_outputs={"variables": [{"name": "m", "type": type_}]}, **kw)
        return [f.name for f in svc.record("golden", repo.request()).fingerprints
                if f.category == "measurement"]
    assert key("float[12]") == ["measurement_version"]
    assert set(key("float[3][4]")) == {"measurement_version", "array_dimensions"}
    assert "array_dimensions" not in key("float[3][4]", simulator_backend="gem5")


# -- a physical board --------------------------------------------------------

def _hardware(tmp_path, **config):
    lc = LoadedCampaign(path=tmp_path / "c.yaml", root=tmp_path, benchmark="b",
                        config={"simulator_backend": "hardware", **config})
    return PackageSimulator(ContentHasher(), "1.26.0").fingerprint(lc).value


@pytest.fixture
def probe(tmp_path, monkeypatch):
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    root = tmp_path / "home" / "probes" / "hfim-probe-fake" / "1.0.0"
    _exe(root / "bin" / "server", "#!/bin/sh\n# server 1\n")
    (root / "manifest.yaml").write_text(yaml.safe_dump({
        "name": "hfim-probe-fake", "version": "1.0.0", "core": ">=1.0,<9",
        "server": {"command": "bin/server", "args": ["-f", "{config}"], "ready": "Listening"}}))
    return root


def test_a_hardware_campaign_is_identified_by_its_probe(tmp_path, probe, monkeypatch):
    """Never by the QEMU of the host, which it does not run."""
    import fim.core.machine_binding as binding
    monkeypatch.setattr(binding, "qemu_binding",
                        lambda *a, **k: pytest.fail("a hardware campaign asked for a QEMU"))
    ref = {"probe": "hfim-probe-fake@1.0.0"}
    first = _hardware(tmp_path, **ref)
    assert _hardware(tmp_path, **ref) == first != _hardware(tmp_path)
    (probe / "bin" / "server").write_text("#!/bin/sh\n# server 2\n")
    second = _hardware(tmp_path, **ref)
    assert second != first
    manifest = probe / "manifest.yaml"
    manifest.write_text(manifest.read_text().replace("Listening", "Ready"))
    assert _hardware(tmp_path, **ref) not in (first, second)


def test_a_probe_that_is_not_installed_still_plans(tmp_path, monkeypatch):
    """An unmanaged probe server is already running; its package may not be here."""
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "nothing"))
    try:
        value = _hardware(tmp_path, probe="hfim-probe-fake@1.0.0")
    except SimulatorRefused as e:
        pytest.fail(str(e))
    assert value != _hardware(tmp_path)


def test_the_point_of_a_pc_trigger_is_in_the_golden(tmp_path):
    """Its Golden counts the hits of that PC; a time trigger's does not."""
    time = _hardware(tmp_path)
    assert _hardware(tmp_path, inject_at_symbol="step") == time
    for pc in ({"hardware_trigger": "pc"}, {"injection_mode": "breakpoint"}):
        at = _hardware(tmp_path, inject_at_symbol="step", **pc)
        assert at != time
        assert at != _hardware(tmp_path, inject_at_symbol="other", **pc)
        assert at != _hardware(tmp_path, inject_at_symbol="step", inject_at_offset=4, **pc)
    a, b = (_hardware(tmp_path, hardware_trigger="pc", inject_at_addr=v) for v in (16, "0x10"))
    assert a == b != _hardware(tmp_path, hardware_trigger="pc", inject_at_addr=32)
