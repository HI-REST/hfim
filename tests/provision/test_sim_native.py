# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim sim install` in native form and QEMU parity."""

import subprocess
import sys
from pathlib import Path

from fim import cli
from fim.core.simulator_manifest import resolve_simulator

from .conftest import STUB_SIM, copy_stub

REPO = Path(__file__).resolve().parents[2]


def _setup(tmp_path, monkeypatch):
    pkg = copy_stub(tmp_path, "hfim-sim-stub", STUB_SIM)
    log = tmp_path / "stub.log"
    home = tmp_path / "opt" / "home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.setenv("STUB_LOG", str(log))
    monkeypatch.setenv("HFIM_SIM_STUB", "unset-below")
    monkeypatch.delenv("HFIM_SIM_STUB")
    monkeypatch.chdir(tmp_path)
    return pkg, log, home


def test_native_install_runs_install_script_and_registers_prefix(tmp_path, monkeypatch):
    pkg, log, home = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    # The Server's Machine Environment states where native builds go;
    # without it they would land in $HFIM_HOME/sim.
    monkeypatch.setenv("HFIM_NATIVE_ROOT", str(tmp_path / "opt" / "sim"))
    assert cli.main(["sim", "install", "hfim-sim-stub", str(pkg), "--no-update"]) == 0
    prefix = (tmp_path / "opt" / "sim" / "hfim-sim-stub" / "1.0.0").resolve()
    assert log.read_text().splitlines() == [f"install.sh HFIM_SIM_STUB={prefix}"]
    registered = (home / "simulators" / "hfim-sim-stub" / "1.0.0" / "manifest.yaml").read_text()
    assert "${HFIM_SIM_STUB}" not in registered and str(prefix) in registered

    sim = resolve_simulator({"simulator": "hfim-sim-stub@1.0.0"}, "1.11.12")
    assert sim.form == "native" and sim.root == str(prefix)
    assert sim.binary("riscv64") == f"{prefix}/bin/qemu-system-riscv64"
    assert Path(sim.binary("riscv64")).is_file()
    assert sim.plugins["icount_breakpoint"] == f"{prefix}/lib/libicount_breakpoint.so"


def test_without_runtime_runs_build_sh(tmp_path, monkeypatch):
    pkg, log, home = _setup(tmp_path, monkeypatch)
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    assert cli.main(["sim", "install", "hfim-sim-stub", str(pkg), "--no-update"]) == 0
    assert log.read_text().splitlines() == ["build.sh"]
    registered = (home / "simulators" / "hfim-sim-stub" / "1.0.0" / "manifest.yaml").read_text()
    assert registered == (pkg / "manifest.yaml").read_text()
    assert not (tmp_path / "opt" / "sim").exists()


def test_parity_qemu_unchanged():
    """AS test_qemu_unchanged and its offline guards stay green."""
    r = subprocess.run([sys.executable, "-m", "pytest", "tests/test_backend_parity.py",
                        "-q", "-p", "no:cacheprovider"], cwd=REPO, capture_output=True,
                       text=True)
    tail = r.stdout.strip().splitlines()[-1]
    assert r.returncode == 0, r.stdout[-2000:]
    assert "passed" in tail and "failed" not in tail and "error" not in tail
