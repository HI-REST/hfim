# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The board owns its machine and CPU.

The board states its QEMU machine, CPU and memory under emulation:, so a
campaign on a C906 board boots a C906 CPU rather than the simulator
package's default, and its hart count is the length of cpu.harts. A campaign may
state its own; the package's default comes last. A CPU the pinned package
does not provide stops the run before QEMU starts.
"""
import itertools
import os
from unittest.mock import patch

import pytest
import yaml

from fim.core import machine_binding
from fim.core import simulator_manifest as sm
from fim.core.configuration import schema
from fim.core.qemu_launch import cpu_origin, qemu_launch
from tests.xt.test_package_backend import _campaign, _golden, _register, home  # noqa: F401


def _board(tmp_path, emulation=None, harts=None, clusters=None):
    """A board.yaml of its own: boards are cached by path."""
    data = {"emulation": dict(emulation or {})}
    if harts is not None:
        data["cpu"] = {"harts": harts}
    if clusters is not None:
        data.setdefault("cpu", {})["clusters"] = clusters
    spec = tmp_path / f"board-{next(_boards)}" / "board.yaml"
    spec.parent.mkdir()
    spec.write_text(yaml.safe_dump(data))
    return str(spec)


_boards = itertools.count()
C906 = {"qemu_machine": "virt", "qemu_cpu": "c906fdv", "qemu_memory": "512M"}


# -- the order: campaign, board, package --------------------------------------

def test_the_board_beats_the_package_default(tmp_path):
    spec = _board(tmp_path, C906, harts=[{"hart": 0}, {"hart": 1}])  # states its machine
    view = qemu_launch({"board_spec": spec}, "pkg-machine", "rv64")
    assert (view.machine, view.cpu, view.memory, view.num_cores) == ("virt", "c906fdv", "512M", 2)


def test_the_campaign_beats_the_board(tmp_path):
    spec = _board(tmp_path, C906, harts=[{"hart": 0}, {"hart": 1}])
    view = qemu_launch({"board_spec": spec, "qemu_machine": "sifive_u", "qemu_cpu": "rv64",
                        "qemu_memory": "1G", "num_cores": 1}, "pkg-machine", "pkg-cpu")
    assert (view.machine, view.cpu, view.memory, view.num_cores) == ("sifive_u", "rv64", "1G", 1)


def test_without_a_board_the_package_default_stands(tmp_path):
    view = qemu_launch({"board_spec": _board(tmp_path)}, "virt", "rv64")
    assert (view.machine, view.cpu, view.memory, view.num_cores) == ("virt", "rv64", "256M", 1)


def test_a_hart_count_given_as_a_number(tmp_path):
    spec = _board(tmp_path, {"qemu_machine": "virt"}, harts=5)
    assert qemu_launch({"board_spec": spec}, "virt", "rv64").num_cores == 5


def test_harts_counted_per_cluster(tmp_path):
    spec = _board(tmp_path, {"qemu_machine": "virt"}, harts=[1, 4])
    assert qemu_launch({"board_spec": spec}, "virt", "rv64").num_cores == 5


def test_a_board_that_states_no_machine_keeps_one_hart(tmp_path):
    """cpu.harts then describes the silicon; what QEMU starts is the
    campaign's to say, one hart unless it says more."""
    spec = _board(tmp_path, {"qemu_cpu": "rv64"}, harts=[1, 4])
    assert qemu_launch({"board_spec": spec}, "virt", "rv64").num_cores == 1


def test_who_asked_for_the_cpu(tmp_path):
    spec = _board(tmp_path, C906)
    assert cpu_origin({"board_spec": spec, "qemu_cpu": "rv64"}) == "the campaign's qemu_cpu"
    assert cpu_origin({"board_spec": spec}) == "board.yaml (emulation.qemu_cpu)"
    assert cpu_origin({"board_spec": _board(tmp_path)}) == "the simulator package's default"


def test_the_machine_shape_is_execution_setup():
    props = {p.key: p for p in schema.BOARD}
    for name in ("emulation.qemu_machine", "emulation.qemu_cpu", "emulation.qemu_memory"):
        assert props[name].group == schema.Group.EXECUTION_SETUP, name
    assert "board.qemu_machine" not in props


# -- the check -----------------------------------------------------------------

def _pkg(home, name, cpus, version="1.0.0"):
    archs = {"riscv64": {"machine": "virt", "cpu": cpus[0], "cpus": list(cpus)}}
    _register(home, name, version, ["qemu"], archs=archs)
    return sm.resolve_simulator({"simulator": f"{name}@{version}"}, "1.13.0")


def test_a_cpu_the_package_lists_passes(home):
    sm.check_cpu(_pkg(home, "upstream", ["rv64", "thead-c906"]), "riscv64", "thead-c906", "x")


# -- a package whose manifest lists no CPUs: its QEMU is asked ---------------------
# hfim-sim-qemu 9.2.3 as its tag installs it lists none, and an install is
# never registered again, so its QEMU's own `-cpu help` is the list.

FAKE_DOCKER = """#!/bin/sh
echo "$*" >> "$FAKE_DOCKER_LOG"
case "$1 $2" in
  "image inspect") [ -f "$FAKE_CPUS/$3" ] ;;
  "run --rm") [ "$5 $6" = "-cpu help" ] && cat "$FAKE_CPUS/$3" ;;
esac
"""
CPU_HELP = "Available CPUs:\n  max\n  rv64\n  thead-c906\n"


@pytest.fixture
def docker(tmp_path, monkeypatch):
    """A docker that has the images given a `-cpu help` answer under the
    directory it yields, and logs every call."""
    bin_, cpus = tmp_path / "bin", tmp_path / "cpus"
    bin_.mkdir()
    cpus.mkdir()
    (bin_ / "docker").write_text(FAKE_DOCKER)
    (bin_ / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CPUS", str(cpus))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(tmp_path / "docker.log"))
    (tmp_path / "docker.log").write_text("")
    machine_binding._cpus_answered.cache_clear()
    yield cpus
    machine_binding._cpus_answered.cache_clear()


def _docker_calls(tmp_path):
    return (tmp_path / "docker.log").read_text().splitlines()


def test_a_package_that_lists_no_cpus_is_checked_against_its_qemu(home, docker):
    _register(home, "plain", "9.2.3", ["qemu"])
    (docker / "plain:9.2.3").write_text(CPU_HELP)
    sim = sm.resolve_simulator({"simulator": "plain@9.2.3"}, "1.14.0")
    sm.check_cpu(sim, "riscv64", "thead-c906", "x")
    with pytest.raises(sm.SimulatorManifestError) as e:
        sm.check_cpu(sim, "riscv64", "c906fdv", "board.yaml (emulation.qemu_cpu)")
    assert "plain@9.2.3 does not provide (it lists max, rv64, thead-c906)" in str(e.value)


def test_its_qemu_is_asked_once(home, docker, tmp_path):
    _register(home, "plain", "9.2.3", ["qemu"])
    (docker / "plain:9.2.3").write_text(CPU_HELP)
    sim = sm.resolve_simulator({"simulator": "plain@9.2.3"}, "1.14.0")
    for _ in range(3):
        sm.check_cpu(sim, "riscv64", "rv64", "x")
    assert [c for c in _docker_calls(tmp_path) if c.startswith("run")] == [
        "run --rm plain:9.2.3 /opt/acme/bin/qemu-system-riscv64 -cpu help"]


def test_an_image_that_is_not_here_is_not_pulled_to_ask_it(home, docker, tmp_path):
    _register(home, "plain", "1.0.0", ["qemu"])
    sim = sm.resolve_simulator({"simulator": "plain@1.0.0"}, "1.14.0")
    sm.check_cpu(sim, "riscv64", "anything", "x")             # cannot say: not checked
    assert _docker_calls(tmp_path) == ["image inspect plain:1.0.0"]


def test_a_manifest_that_lists_its_cpus_is_believed_without_asking(home, docker, tmp_path):
    sm.check_cpu(_pkg(home, "upstream", ["rv64", "thead-c906"]), "riscv64", "rv64", "x")
    assert _docker_calls(tmp_path) == []


def test_a_native_qemu_is_asked_directly(tmp_path):
    qemu = tmp_path / "qemu-system-riscv64"
    qemu.write_text("#!/bin/sh\n[ \"$1 $2\" = \"-cpu help\" ] && printf '"
                    "Available CPUs:\\n  rv64\\n  thead-c906\\n  x86 says more than a name\\n'\n")
    qemu.chmod(0o755)
    machine_binding._cpus_answered.cache_clear()
    assert machine_binding._cpus_answered(str(qemu), None) == ("rv64", "thead-c906")
    assert machine_binding._cpus_answered(str(tmp_path / "missing"), None) == ()
    machine_binding._cpus_answered.cache_clear()


def test_a_missing_cpu_names_the_package_that_has_it(home):
    _pkg(home, "xuantie", ["c906fdv", "rv64"], version="9.0.0")
    upstream = _pkg(home, "upstream", ["rv64", "thead-c906"], version="9.2.3")
    with pytest.raises(sm.SimulatorManifestError) as e:
        sm.check_cpu(upstream, "riscv64", "c906fdv", "board.yaml (emulation.qemu_cpu)")
    msg = str(e.value)
    assert "board.yaml (emulation.qemu_cpu) asks for CPU c906fdv" in msg
    assert "upstream@9.2.3 does not provide" in msg and "rv64, thead-c906" in msg
    assert "pin simulator: xuantie@9.0.0" in msg and "qemu_cpu:" in msg


def test_a_missing_cpu_nobody_has_says_so(home):
    upstream = _pkg(home, "upstream", ["rv64"])
    with pytest.raises(sm.SimulatorManifestError, match="No installed package lists it"):
        sm.check_cpu(upstream, "riscv64", "c906fdv", "x")


# -- before boot, in the golden run and the campaign ------------------------------

@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_the_golden_stops_before_boot(_elf, _ckpt, _gdb, qemu_cls, home, tmp_path):
    from fim.scripts.run_golden import GoldenRunError
    _pkg(home, "acme-emu", ["rv64"])
    runner = _golden(tmp_path, {"simulator": "acme-emu@1.0.0",
                                "board_spec": _board(tmp_path, C906)})
    with pytest.raises(GoldenRunError, match="asks for CPU c906fdv"):
        runner._initialize_controllers()
    qemu_cls.assert_not_called()


@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_the_golden_boots_the_board_cpu(_elf, _ckpt, _gdb, qemu_cls, home, tmp_path):
    _pkg(home, "acme-emu", ["rv64", "c906fdv"])
    runner = _golden(tmp_path, {"simulator": "acme-emu@1.0.0",
                                "board_spec": _board(tmp_path, C906)})
    runner._initialize_controllers()
    assert qemu_cls.call_args.kwargs.get("cpu") == "c906fdv"


@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_a_firmware_boot_is_not_checked(_elf, _ckpt, _gdb, qemu_cls, home, tmp_path):
    _pkg(home, "acme-emu", ["rv64"])
    fw = tmp_path / "hss.elf"
    fw.write_bytes(b"\x7fELF")
    runner = _golden(tmp_path, {"simulator": "acme-emu@1.0.0", "firmware_path": str(fw),
                                "firmware_entry": "0x80000000",
                                "board_spec": _board(tmp_path, C906, clusters=1)})
    runner._initialize_controllers()
    qemu_cls.assert_called_once()


@patch("fim.campaigns.base_campaign.QEMUController")
@patch("fim.campaigns.base_campaign.GDBController")
@patch("fim.campaigns.base_campaign.CheckpointManager")
def test_the_campaign_stops_before_boot(_ckpt, _gdb, qemu_cls, home, tmp_path, monkeypatch):
    from fim.campaigns.base_campaign import CampaignSetupError
    monkeypatch.chdir(tmp_path)
    _pkg(home, "acme-emu", ["rv64"])
    campaign = _campaign(tmp_path, "acme-emu@1.0.0", board_spec=_board(tmp_path, C906))
    with pytest.raises(CampaignSetupError, match="asks for CPU c906fdv"):
        campaign.setup()
    qemu_cls.assert_not_called()


# -- one derivation for every reader --------------------------------------------

def test_the_resolver_takes_the_machine_from_the_board(tmp_path, monkeypatch):
    """A PolarFire campaign without num_cores (the board lists 5 harts) and
    with target_cluster: 1 failed validation as if it had one hart: the
    board's shape reached qemu_launch but not the resolved configuration."""
    from tests.artifacts.realrepo import RealRepo
    repo = RealRepo(tmp_path, monkeypatch, kind="template")
    repo.board["cpu"]["harts"] = [{"hart": h, "cluster": 0 if h == 0 else 1} for h in range(5)]
    repo.board["emulation"].update({"qemu_machine": "microchip-icicle-kit", "qemu_memory": "2G"})
    repo.write_board()
    repo.campaign("c", num_cores=None, qemu_machine=None, target_cluster=1)
    from fim.core.configuration.resolver import resolve
    config = resolve(str(repo.path("c")))
    assert config["num_cores"] == 5 and config["qemu_machine"] == "microchip-icicle-kit"
    assert config["qemu_memory"] == "2G"
    origin = config.origins["num_cores"]
    assert origin.source == "derived" and origin.derived_from == ("cpu.harts",)


def test_a_campaign_value_still_beats_the_board(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    repo = RealRepo(tmp_path, monkeypatch, kind="template")
    repo.board["emulation"]["qemu_memory"] = "2G"
    repo.write_board()
    repo.campaign("c", qemu_memory="4G")
    from fim.core.configuration.resolver import resolve
    assert resolve(str(repo.path("c")))["qemu_memory"] == "4G"
