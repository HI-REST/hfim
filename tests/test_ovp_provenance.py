# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The OVP backend in the standard provenance: its runtime is not filed as
toolchain.qemu_resolved, and a QEMU plugin found on the machine is not
recorded as its input. OVP has its own section and no QEMU plugin; QEMU's
record is unchanged."""
import os

from fim.utils.provenance import CampaignProvenance
from tests.ovp_support import FIB_ELF

OVP_IDENTITY = {"simulator": "hfim-sim-ovp@0.1.0", "driver_digest": "fa30dac1",
                "model": "riscv.ovpworld.org/processor/riscv/1.0", "variant": "RV64GC",
                "host_files": {"runtime_loader": "77ac", "processor_model": "6a7b"},
                "licence": "resolved from IMPERASD_LICENSE_FILE"}
QEMU_RESOLVED = {"simulator": "hfim-sim-qemu@9.2.2", "form": "native",
                 "qemu_path": "/opt/qemu/bin/qemu-system-riscv64", "machine": "virt"}


def _provenance(tmp_path, backend, resolved):
    cfg_path = tmp_path / "c.yaml"
    cfg_path.write_text("benchmark: fibonacci\n")
    config = {"benchmark": "fibonacci", "seed": 1, "num_injections": 1,
              "simulator_backend": backend, "injection_mode": "icount",
              "output_dir": str(tmp_path / "out")}
    p = CampaignProvenance("c1", config, str(cfg_path), str(FIB_ELF))
    p.record_simulator(resolved)
    return p._input_hashes, p._toolchain_info


def test_ovp_provenance_names_its_own_runtime_and_no_qemu_plugin(tmp_path, monkeypatch):
    # A QEMU icount plugin where provenance looks for one.
    (tmp_path / "fim" / "plugins").mkdir(parents=True)
    (tmp_path / "fim" / "plugins" / "libicount_breakpoint.so").write_bytes(b"plugin")
    monkeypatch.chdir(tmp_path)

    inputs, toolchain = _provenance(tmp_path, "ovp", OVP_IDENTITY)
    assert "qemu_plugin" not in inputs
    assert "qemu_resolved" not in toolchain and "qemu" not in toolchain
    assert toolchain["simulator_resolved"] == dict(OVP_IDENTITY, backend="ovp")

    # QEMU on the same machine: the plugin and qemu_resolved, as before.
    inputs, toolchain = _provenance(tmp_path, "qemu", QEMU_RESOLVED)
    assert inputs["qemu_plugin"]["path"] == "fim/plugins/libicount_breakpoint.so"
    assert toolchain["qemu_resolved"] == QEMU_RESOLVED
    assert "simulator_resolved" not in toolchain


def test_existing_backends_keep_qemu_resolved(tmp_path):
    for backend in ("gem5", "hardware"):
        _, toolchain = _provenance(tmp_path, backend, {"simulator": "x@1"})
        assert toolchain["qemu_resolved"] == {"simulator": "x@1"}, backend
        assert "simulator_resolved" not in toolchain
