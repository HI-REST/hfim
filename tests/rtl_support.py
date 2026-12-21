# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Shared set-up for the RTL backend tests.

The package (HI-REST/hfim-sim-rtl) lives in its own repository. Tests that
read its manifest find a checkout through HFIM_SIM_RTL_SRC, else beside this
repository, and skip without one. Tests that run the simulation need the
package's docker image (built by its build.sh, or `hfim sim install --path`)
and skip without Docker or the image; the native-form tests need a native
install of the checkout (its install.sh), named by HFIM_SIM_RTL_NATIVE, and
skip without one. There is no fake testbench: every integration check runs
the real one.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
NO_CHECKOUT = "needs an hfim-sim-rtl checkout (set HFIM_SIM_RTL_SRC)"


def rtl_checkout():
    """The hfim-sim-rtl checkout: HFIM_SIM_RTL_SRC, else a sibling of this
    repository. None when there is none."""
    suffix = ROOT.name[len("hfim"):] if ROOT.name.startswith("hfim-") else ""
    candidates = [Path(os.environ["HFIM_SIM_RTL_SRC"])] if os.environ.get("HFIM_SIM_RTL_SRC") else []
    candidates += [ROOT.parent / "hfim-sim-rtl", ROOT.parent / f"hfim-sim-rtl{suffix}"]
    return next((c for c in candidates if (c / "manifest.yaml").is_file()), None)


def package_checkout() -> Path:
    """The checkout, or skip the test."""
    named = os.environ.get("HFIM_SIM_RTL_SRC")
    if named and not (Path(named) / "manifest.yaml").is_file():
        pytest.fail(f"HFIM_SIM_RTL_SRC={named} is not an hfim-sim-rtl checkout (no manifest.yaml)")
    found = rtl_checkout()
    if found is None:
        pytest.skip(NO_CHECKOUT)
    return found


def manifest() -> dict:
    return yaml.safe_load((package_checkout() / "manifest.yaml").read_text())


def image() -> str:
    """The package's docker image, or skip when Docker or the image is missing."""
    ref = manifest()["runtime"]["docker"]["image"]
    if shutil.which("docker") is None:
        pytest.skip("needs docker")
    found = subprocess.run(["docker", "image", "inspect", ref], capture_output=True)
    if found.returncode != 0:
        pytest.skip(f"needs the docker image {ref} (run the package's build.sh)")
    return ref


def pin() -> str:
    m = manifest()
    return f"{m['name']}@{m['version']}"


# -- a controller on the real package ----------------------------------------

FIX = ROOT / "tests" / "fixtures" / "rtl"
SUM_ELF = FIX / "sum_riscv32.elf"
DMR_ELF = FIX / "sum_dmr_riscv32.elf"


def install_package(tmp_path, monkeypatch, data=None):
    """Register the checkout's manifest as `hfim sim install --path` does, in
    a private HFIM_HOME. The image is the real one (skip without it)."""
    image()
    data = dict(data or manifest())
    home = tmp_path / "hfim_home"
    reg = home / "simulators" / data["name"] / str(data["version"])
    reg.mkdir(parents=True, exist_ok=True)
    (reg / "manifest.yaml").write_text(yaml.safe_dump(data))
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    monkeypatch.delenv("HFIM_SIM_RTL", raising=False)
    return reg / "manifest.yaml"


def native_prefix() -> Path:
    """The native install of the checkout (HFIM_SIM_RTL_NATIVE), or skip."""
    named = os.environ.get("HFIM_SIM_RTL_NATIVE")
    if not named:
        pytest.skip("needs a native install of hfim-sim-rtl (set HFIM_SIM_RTL_NATIVE)")
    prefix = Path(named)
    if not os.access(prefix / "bin" / "hfim-rtl-picorv32", os.X_OK):
        pytest.fail(f"HFIM_SIM_RTL_NATIVE={named} has no bin/hfim-rtl-picorv32")
    return prefix


def install_native(tmp_path, monkeypatch):
    """Register the checkout's manifest as `hfim sim install --path` does
    under HFIM_RUNTIME=native: the prefix written where the manifest says
    ${HFIM_SIM_RTL}. The account runs natively, as a Server account does."""
    prefix = native_prefix()
    text = (package_checkout() / "manifest.yaml").read_text().replace("${HFIM_SIM_RTL}",
                                                                       str(prefix))
    data = yaml.safe_load(text)
    home = tmp_path / "hfim_home"
    reg = home / "simulators" / data["name"] / str(data["version"])
    reg.mkdir(parents=True, exist_ok=True)
    (reg / "manifest.yaml").write_text(text)
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    unset_root(monkeypatch)
    return prefix


def unset_root(monkeypatch):
    """HFIM_SIM_RTL unset for the test, and as it was after it. Resolving the
    native form exports the root it finds into os.environ when none is set,
    which a plain delenv of an absent variable would not undo."""
    monkeypatch.setenv("HFIM_SIM_RTL", "")
    monkeypatch.delenv("HFIM_SIM_RTL")


def write_faultlist(path, rows, target_type="flop"):
    """rows: (injection_id, cycle, target, bit)."""
    lines = ["injection_id,instruction_count,target_type,target_name,bit_position"]
    lines += [f"{i},{n},{target_type},{r},{b}" for i, n, r, b in rows]
    Path(path).write_text("\n".join(lines) + "\n")
    return str(path)


def rtl_config(tmp_path, elf=SUM_ELF, rows=((1, 300, "cpuregs[14]", 4),), **over):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    cfg = {
        "benchmark": "sum", "seed": 1, "num_injections": len(rows) if rows else 10,
        "timeout": 60, "simulator": pin(), "simulator_backend": "rtl",
        "target_types": ["flop"], "target_elements": ["all"], "fault_model": "single_bit_flip",
        "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]},
        "elf_path": str(elf), "output_dir": str(out),
    }
    if rows:
        cfg["faultlist_csv"] = write_faultlist(tmp_path / "faults.csv", rows,
                                               (over.get("target_types") or ["flop"])[0])
    cfg.update(over)
    return cfg


@pytest.fixture(autouse=True)
def testbenches_stopped():
    """Autouse in a module that imports it. A controller of a package with
    `batch: true` keeps its workers' testbenches until cleanup(), as a
    campaign does; a test that never calls it leaves none for the next."""
    yield
    from fim.core import rtl_protocol
    rtl_protocol.kill_live()


def new_controller(cfg):
    from fim.core.rtl_simulator import RTLSimulatorController
    c = RTLSimulatorController()
    c.setup(cfg)
    return c


def golden_dir_from(controller, tmp_path, elf=SUM_ELF, name="sum"):
    """Run the controller's golden and write the files a golden writes."""
    import json
    g = tmp_path / "golden" / name
    g.mkdir(parents=True, exist_ok=True)
    res = controller.run_golden(str(elf), timeout=60)
    (g / "trace.json").write_text(json.dumps(res.trace, default=str))
    # The checkpoints (a package with checkpoints: true) beside trace.json,
    # as run_golden leaves them; the rows start from them.
    from fim.core.rtl_simulator import CHECKPOINTS_FILE
    taken = Path(controller._output_dir) / CHECKPOINTS_FILE
    if taken.is_file():
        shutil.copy(taken, g / CHECKPOINTS_FILE)
    controller.set_golden_dir(str(g))
    (g / "observable_state.json").write_text(json.dumps(res.observable_state, default=str))
    (g / "expected_output.txt").write_text(res.output)
    return g, res
