# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Shared set-up for the OVP backend tests (phase OVP-register).

An installed hfim-sim-ovp package in a private HFIM_HOME, whose driver is
tests/fixtures/ovp/fake_driver.py, on a fake SDK tree that has the runtime
files the manifest names. No licensed runtime is needed. The manifest is
the test copy in tests/fixtures/ovp/manifest.yaml.

The package's own files (the driver source) live in HI-REST/hfim-sim-ovp.
Tests that read them find a checkout through HFIM_SIM_OVP_SRC, else beside
this repository (a worktree's siblings carry its suffix: hfim-gt beside
hfim-sim-ovp-gt), and skip without one.
"""
import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "ovp"
MANIFEST = FIX / "manifest.yaml"
FIB_ELF = FIX / "fibonacci_riscv64.elf"
WITNESS_ELF = FIX / "witness" / "witness.elf"
LICENCE = "2702@licence-host.invalid"
VERSION = yaml.safe_load(MANIFEST.read_text())["version"]
PROTOCOL = str(yaml.safe_load(MANIFEST.read_text())["protocol"])
PIN = f"hfim-sim-ovp@{VERSION}"
NO_CHECKOUT = "needs an hfim-sim-ovp checkout (set HFIM_SIM_OVP_SRC)"


def ovp_checkout():
    """The hfim-sim-ovp checkout: HFIM_SIM_OVP_SRC, else a sibling of this
    repository. None when there is none."""
    suffix = ROOT.name[len("hfim"):] if ROOT.name.startswith("hfim-") else ""
    candidates = [Path(os.environ["HFIM_SIM_OVP_SRC"])] if os.environ.get("HFIM_SIM_OVP_SRC") else []
    candidates += [ROOT.parent / "hfim-sim-ovp", ROOT.parent / f"hfim-sim-ovp{suffix}"]
    return next((c for c in candidates if (c / "manifest.yaml").is_file()), None)


def package_checkout():
    """The checkout, or skip the test."""
    named = os.environ.get("HFIM_SIM_OVP_SRC")
    if named and not (Path(named) / "manifest.yaml").is_file():
        pytest.fail(f"HFIM_SIM_OVP_SRC={named} is not an hfim-sim-ovp checkout (no manifest.yaml)")
    found = ovp_checkout()
    if found is None:
        pytest.skip(NO_CHECKOUT)
    return found


def driver_source():
    """The text of the real driver, driver/hfim_ovp_driver.c, or skip."""
    return (package_checkout() / "driver" / "hfim_ovp_driver.c").read_text()


def install_package(tmp_path, monkeypatch, scenario=None, *, backends=None, boards=None,
                    licence=True, runtime=True, driver=True, version=None):
    """Register the package as `hfim sim install` would, with the fake
    driver as its binary. Returns a dict of the paths made. version="0.1.0"
    registers the protocol-1 release (manifest without `protocol:`), and
    "0.1.0"/"0.2.0" a manifest without `register_classes`, and "0.1.0" to
    "0.3.0" one without `window_edges`, as a machine that installed them
    before has them."""
    version = version or VERSION
    home = tmp_path / "hfim_home"
    sdk = tmp_path / "sdk"
    (sdk / "bin" / "Linux64").mkdir(parents=True)
    model_dir = sdk / "lib" / "Linux64" / "ImperasLib" / "riscv.ovpworld.org" / "processor" / "riscv" / "1.0"
    model_dir.mkdir(parents=True)
    (sdk / "bin" / "Linux64" / "libRuntimeLoader.so").write_bytes(b"runtime loader v1")
    (model_dir / "model.so").write_bytes(b"riscv model v1")

    prefix = tmp_path / "sim" / "hfim-sim-ovp" / version
    (prefix / "bin").mkdir(parents=True)
    drv = prefix / "bin" / "hfim-ovp-driver"
    if driver:
        drv.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FIX / "fake_driver.py"}" "$@"\n')
        drv.chmod(drv.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    text = MANIFEST.read_text().replace("${HFIM_SIM_OVP}", str(prefix))
    data = yaml.safe_load(text)
    data["version"] = version
    if version == "0.1.0":
        data.pop("protocol", None)
    if version in ("0.1.0", "0.2.0"):
        data.pop("register_classes", None)
    if version in ("0.1.0", "0.2.0", "0.3.0"):
        data.pop("window_edges", None)
    if version in ("0.2.0", "0.3.0", "0.3.1"):
        data["protocol"] = 2
    if version in ("0.4.0", "0.4.1"):
        data["protocol"] = 3
    if version in ("0.5.0", "0.5.1"):
        data["protocol"] = 4
    if version not in (VERSION,) and version < "0.6.0":
        data.pop("harts", None)                          # several harts from 0.6.0
    if version not in (VERSION,) and version < "0.6.1":
        data.pop("hart_coordinate", None)                # per-hart coordinate from 0.6.1
    if version not in (VERSION,) and version < "0.6.2":
        data.pop("watch_range", None)                    # memory watch range from 0.6.2
    if version not in (VERSION,) and version < "0.6.3":
        data.pop("hart_histogram", None)                 # histogram over every hart from 0.6.3
    if version not in (VERSION,) and version < "0.6.5":
        data.pop("slice_edges", None)                    # slice edges from 0.6.5
    if version not in (VERSION,) and version == "0.6.5":
        data["slice_edges"] = True                       # revision 2 from 0.6.6
    if version not in (VERSION,) and version == "0.6.6":
        data["slice_edges"] = 2                          # revision 3 from 0.6.7
    if version not in (VERSION,) and version < "0.6.8":
        data.pop("stack_live_sp", None)                  # the stopping hart's sp from 0.6.8
    if version not in (VERSION,) and version == "0.6.8":
        data["stack_live_sp"] = "stop"                   # revision 2 from 0.6.9 (BYTES hart=)
    if version in ("0.3.0", "0.3.1", "0.4.0", "0.4.1", "0.5.0"):
        data["register_classes"] = ["int", "fp", "pc"]   # csr from 0.5.1
    if backends is not None:
        data["backends"] = backends
    if boards is not None:
        data["boards"] = boards
    reg = home / "simulators" / "hfim-sim-ovp" / version
    reg.mkdir(parents=True)
    (reg / "manifest.yaml").write_text(yaml.safe_dump(data))

    monkeypatch.setenv("HFIM_HOME", str(home))
    # The package root, as an installed native package is found; set through
    # monkeypatch so the export resolve_simulator makes does not outlive the test.
    monkeypatch.setenv("HFIM_SIM_OVP", str(reg))
    if runtime:
        monkeypatch.setenv("IMPERAS_HOME", str(sdk))
    else:
        monkeypatch.delenv("IMPERAS_HOME", raising=False)
    monkeypatch.delenv("LM_LICENSE_FILE", raising=False)
    if licence:
        monkeypatch.setenv("IMPERASD_LICENSE_FILE", LICENCE)
    else:
        monkeypatch.delenv("IMPERASD_LICENSE_FILE", raising=False)
    set_scenario(tmp_path, monkeypatch, scenario or {})
    return {"home": home, "sdk": sdk, "driver": drv, "model": model_dir / "model.so",
            "manifest": reg / "manifest.yaml"}


def set_scenario(tmp_path, monkeypatch, scenario):
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    monkeypatch.setenv("HFIM_OVP_FAKE_SCENARIO", str(path))
    return path


def write_faultlist(path, rows):
    """rows: (injection_id, instruction_count, register, bit)."""
    lines = ["injection_id,instruction_count,target_type,target_name,bit_position"]
    lines += [f"{i},{n},register,{r},{b}" for i, n, r, b in rows]
    Path(path).write_text("\n".join(lines) + "\n")
    return str(path)


def ovp_config(tmp_path, elf=FIB_ELF, rows=((1, 500, "a0", 3),), **over):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    cfg = {
        "benchmark": "fibonacci", "seed": 1, "num_injections": len(rows), "timeout": 30,
        "simulator": PIN, "simulator_backend": "ovp",
        "target_types": ["register"], "fault_model": "single_bit_flip",
        "faultlist_csv": write_faultlist(tmp_path / "faults.csv", rows),
        "hang_icount_factor": 3.0,
        "observable_outputs": {"comparison": "exact",
                               "variables": [{"name": "result", "type": "uint64_t[64]"}]},
        "elf_path": str(elf), "output_dir": str(out),
    }
    cfg.update(over)
    return cfg


def new_controller(cfg):
    from fim.core.ovp_simulator import OVPSimulatorController
    c = OVPSimulatorController()
    c.setup(cfg)
    return c


def golden_dir_from(controller, tmp_path, elf=FIB_ELF):
    """Run the controller's golden and write the files a golden writes."""
    g = tmp_path / "golden" / "fibonacci"
    g.mkdir(parents=True, exist_ok=True)
    res = controller.run_golden(str(elf), timeout=30)
    (g / "trace.json").write_text(json.dumps(res.trace, default=str))
    (g / "observable_state.json").write_text(json.dumps(res.observable_state, default=str))
    (g / "expected_output.txt").write_text(res.output)
    return g, res


def all_text_under(path):
    for p in Path(path).rglob("*"):
        if p.is_file():
            try:
                yield p, p.read_text(errors="replace")
            except OSError:
                continue


__all__ = [n for n in dir() if not n.startswith("_")]
