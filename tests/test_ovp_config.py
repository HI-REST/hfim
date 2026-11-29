# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP backend selection, package agreement and plan refusal."""
import argparse
import subprocess
import sys

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core.ovp_plan import PlanRefused, check_config, check_replay
from fim.core.ovp_simulator import OVPSetupError
from fim.utils.config import ConfigValidationError, validate_config
from tests.ovp_support import PIN, ROOT, install_package, new_controller, ovp_config


def test_ovp_import_is_lazy():
    """Importing core and running the QEMU factory and validation
    never loads an OVP module."""
    code = (
        "import sys\n"
        "import fim.core, fim.campaigns.base_campaign\n"
        "from fim.utils.config import validate_config\n"
        "cfg = {'benchmark': 'fibonacci', 'seed': 1, 'num_injections': 1,\n"
        "       'target_types': ['register'], 'target_registers': ['a0'],\n"
        "       'fault_model': 'single_bit_flip', 'timeout': 30}\n"
        "validate_config(cfg)\n"
        "c = fim.core.create_simulator_controller(cfg)\n"
        "print(type(c).__name__)\n"
        "print(sorted(m for m in sys.modules if 'ovp' in m))\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True,
                         text=True, check=True).stdout.strip().splitlines()
    assert out[-2] == "QEMUSimulatorController"
    assert out[-1] == "[]"
    assert "ovp" in __import__("fim.core", fromlist=["VALID_BACKENDS"]).VALID_BACKENDS


def test_backend_must_match_package(tmp_path, monkeypatch):
    """ovp without a package is refused at validation; a package whose
    manifest does not declare ovp is refused at setup."""
    cfg = ovp_config(tmp_path)
    no_pkg = dict(cfg)
    no_pkg.pop("simulator")
    with pytest.raises(ConfigValidationError, match="names its simulator package"):
        validate_config(no_pkg)

    install_package(tmp_path, monkeypatch, backends=["qemu"])
    with pytest.raises(OVPSetupError, match="does not declare backend 'ovp'"):
        new_controller(cfg)

    install_package(tmp_path / "ok", monkeypatch)
    assert new_controller(ovp_config(tmp_path / "ok")).identity["simulator"] == PIN


def _board(path, name):
    path.write_text(yaml.safe_dump({"board": {"name": name, "architecture": "riscv64"},
                                    "cpu": {"cores": 1}}))
    return str(path)


def test_board_compatibility_refused(tmp_path, monkeypatch):
    """A board the package does not list is refused before any run;
    the package's own board is accepted."""
    install_package(tmp_path, monkeypatch)
    other = ovp_config(tmp_path, board_spec=_board(tmp_path / "c906.yaml", "XuanTie C906"))
    with pytest.raises(OVPSetupError, match="board 'XuanTie C906' is not one hfim-sim-ovp"):
        new_controller(other)
    own = ovp_config(tmp_path, board_spec=_board(tmp_path / "virt.yaml", "hfim-ovp-virt"))
    assert new_controller(own).identity["variant"] == "RV64GC"


@pytest.mark.parametrize("override,needle", [
    # Memory and stuck-at are accepted
    # (memory rows only for stuck-at/multi-bit); caches stay refused.
    ({"target_types": ["cache_l1d"]}, "injects register and memory faults"),
    ({"fault_target": "cache_l1d"}, "injects register and memory faults"),
    ({"num_cores": 5}, "up to 4"),
    ({"num_workers": 4}, "num_workers"),
    ({"checkpoint_locations": ["main"]}, "takes no checkpoints"),
    ({"injection_mode": "timer"}, "instruction count from reset"),
    ({"hang_icount_factor": None}, "instruction budget"),
    ({"hang_icount_factor": 0.5}, "above 1.0"),
])
def test_unsupported_plan_refused(tmp_path, override, needle):
    """Each unsupported campaign setting is refused with what to do,
    by validate_config, before anything runs."""
    cfg = dict(ovp_config(tmp_path), **override)
    with pytest.raises(PlanRefused, match=needle):
        check_config(cfg)
    with pytest.raises(ConfigValidationError, match=needle):
        validate_config(cfg)


@pytest.mark.parametrize("row,needle", [
    (dict(target_name="x0"), "x0 is hardwired"),
    (dict(target_name="zero"), "x0 is hardwired"),
    (dict(target_name="mstatus"), "is not a riscv64 register"),
    (dict(bit_position=64), "outside 0..63"),
    (dict(instruction_count=0), "must be >= 1"),
    (dict(target_type="cache_l1d", target_name="l1d", bit_position=1), "register, memory or csr"),
    (dict(hit_instance=2), "breakpoint-mode"),
])
def test_unsupported_replay_rows_refused(row, needle):
    """Every replay row is checked before the first one runs."""
    base = dict(index=0, instruction_count=10, target_type="register", target_name="a0",
                bit_position=1)
    base.update(row)
    with pytest.raises(PlanRefused, match=needle):
        check_replay([FaultSpec(**base)])


def test_replay_uses_shared_parser(tmp_path):
    """Rows come from FaultSpec.from_csv_row (the shared replay
    parser) and names from canonical_register; OVP has no parser of its own."""
    from fim.campaigns.faultlist_builder import FaultlistBuilder  # noqa: F401  (the loader)
    rows = [{"injection_id": "1", "instruction_count": "7", "target_type": "register",
             "target_name": "a0", "bit_position": "3"},
            {"injection_id": "2", "instruction_count": "9", "target_type": "register",
             "target_name": "t6", "bit_position": "63"},
            {"injection_id": "3", "instruction_count": "11", "target_type": "register",
             "target_name": "RA", "bit_position": "0"}]
    faults = [FaultSpec.from_csv_row(r) for r in rows]
    assert check_replay(faults) == ["x10", "x31", "x1"]
    for name in ("ovp_plan.py", "ovp_simulator.py", "ovp_protocol.py"):
        text = (ROOT / "fim" / "core" / name).read_text()
        assert "import csv" not in text and "DictReader" not in text, name


def test_doctor_reports_ovp_package(tmp_path, monkeypatch, capsys):
    """doctor lists the installed package and says whether this host
    has its runtime and licence, naming the variable, never the value."""
    from fim import cli
    from fim.core.simulator_manifest import host_runtime_status
    paths = install_package(tmp_path, monkeypatch)
    data = yaml.safe_load(paths["manifest"].read_text())
    assert host_runtime_status(data) == ["host runtime: found",
                                         "host licence: from IMPERASD_LICENSE_FILE",
                                         "host files: found"]
    monkeypatch.delenv("IMPERASD_LICENSE_FILE")
    monkeypatch.delenv("IMPERAS_HOME")
    status = host_runtime_status(data)
    assert status[0] == "host runtime: missing (IMPERAS_HOME not set)"
    assert status[1].startswith("host licence: unresolved (set one of IMPERASD_LICENSE_FILE")
    assert host_runtime_status({"name": "hfim-sim-qemu"}) == []

    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    cli._cmd_doctor(argparse.Namespace(board=None, on=None, json=False))
    out = capsys.readouterr().out
    assert PIN in out
    assert "host licence: unresolved" in out
    assert "licence-host.invalid" not in out
