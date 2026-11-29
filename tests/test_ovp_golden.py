# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The OVP Golden: what it measures and what identifies it
Offline, on the protocol-v1 fake driver; nothing here runs the licensed
simulator."""
import json
from pathlib import Path

from fim.core.artifacts import PlanRequest
from tests.ovp_support import install_package, write_faultlist
from tests.test_ovp_outputs import _repo, _run


def test_golden_files_from_driver_fixture(tmp_path, monkeypatch):
    """run_golden --backend ovp writes the standard Golden files with
    the start/end instruction counts from reset and the declared bytes."""
    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40})
    root, elf = _repo(tmp_path)
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    gdir = next(p.parent for p in (root / "golden").rglob("trace.json"))
    trace = json.loads((gdir / "trace.json").read_text())
    # The driver retired 40 at fim_init and 1200 at fim_exit; the window
    # bounds are the coordinates of their first instructions, as QEMU's
    # plugin counts (OVP_MEASUREMENT_VERSION 2).
    assert (trace["total_instructions"], trace["fim_init_icount"], trace["fim_exit_icount"]) \
        == (1201, 41, 1201)
    assert (trace["retired_at_fim_init"], trace["retired_at_fim_exit"]) == (40, 1200)
    assert trace["icount_origin"] == "reset" and trace["exit_code"] == 0
    from tests.ovp_support import PROTOCOL
    assert trace["ovp"]["variant"] == "RV64GC" and trace["ovp"]["ready"]["protocol"] == PROTOCOL
    state = json.loads((gdir / "observable_state.json").read_text())
    assert state["variables"]["result"]["size"] == 512
    assert (gdir / "expected_output.txt").is_file()


def _golden_key(root):
    from fim.core.artifacts.adapters import service_for
    path = root / "campaigns" / "ovp.yaml"
    return service_for(str(path)).record("golden", PlanRequest(path)).key


def test_golden_key_includes_ovp_identity(tmp_path, monkeypatch):
    """The package manifest, the driver binary and the host's runtime
    library and processor model are all in the Golden key."""
    paths = install_package(tmp_path, monkeypatch)
    root, _ = _repo(tmp_path)
    base = _golden_key(root)
    assert base == _golden_key(root)                       # stable

    model = paths["model"]
    old = model.read_bytes()
    model.write_bytes(b"riscv model v2")
    assert _golden_key(root) != base
    model.write_bytes(old)
    assert _golden_key(root) == base

    drv = paths["driver"]
    text = drv.read_text()
    drv.write_text(text + "# rebuilt\n")
    assert _golden_key(root) != base
    drv.write_text(text)

    loader = paths["sdk"] / "bin" / "Linux64" / "libRuntimeLoader.so"
    loader.write_bytes(b"runtime loader v2")
    assert _golden_key(root) != base


def test_invalidation_and_reuse(tmp_path, monkeypatch):
    """An execution setting (the model variant the manifest selects)
    makes a new Golden; changing only the replay rows reuses it."""
    paths = install_package(tmp_path, monkeypatch)
    root, _ = _repo(tmp_path)
    base = _golden_key(root)

    write_faultlist(root / "campaigns" / "faults.csv", [(1, 900, "s1", 7), (2, 901, "t3", 40)])
    assert _golden_key(root) == base

    manifest = paths["manifest"]
    text = manifest.read_text()
    manifest.write_text(text.replace("cpu: RV64GC", "cpu: RV64IMAC"))
    assert _golden_key(root) != base
