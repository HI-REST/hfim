# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every Setting with a probe reaches its Consumer.

Generated from the Key Schema: each Setting whose `probe` is
(view, value_a, value_b, text) is set to value_a and to value_b, and the
Consumer's boundary output for the two must differ, the second showing
`text`. The boundary outputs are real:

  build          the build.sh argument list core computes (the SDK adapter)
  qemu           QEMUController's command line for a kernel boot
  qemu_firmware  the same for a firmware boot
  gem5           the argv GEM5Controller.run_injection would execute, for a
                 controller built from gem5_launch(); subprocess.run is
                 replaced by a recorder, nothing else is

It catches a key the loader accepts and the Build Record hashes while the
build runs without it. A Setting gains a probe when its Consumer's output
can be produced in-process; the others are named in SETTINGS_WITHOUT_PROBE
below.
"""

import subprocess
from pathlib import Path

import pytest

from fim.core.configuration import schema

PROBED = {s.key: s.probe for s in schema.SETTINGS if s.probe}


def _probes(view):
    return sorted(k for k, p in PROBED.items() if p[0] == view)


# -- build ---------------------------------------------------------------------

@pytest.fixture
def sdk12(sdk):
    sdk.write_sdk("1.2.0")
    return sdk


def _build_args(sdk, key, value):
    changes = {key: value} if value is not None else {}
    if key == "simulator_backend":
        # A key of another backend is refused, so the probe
        # drops the fixture's keys the probed backend does not run.
        changes.update({s.key: None for s in schema.SETTINGS
                        if s.backends and value not in s.backends})
    sdk.campaign(**changes)
    svc = sdk.svc()
    return list(svc.program.build_arguments(svc.loader.load(sdk.path())))


@pytest.mark.parametrize("key", _probes("build"))
def test_a_build_setting_reaches_the_build_invocation(sdk12, key):
    _, a, b, text, *base = PROBED[key]
    base = base[0] if base else {}
    first, second = _build_args(sdk12, key, a), _build_args(sdk12, key, b)
    assert first != second, f"{key}: {a!r} and {b!r} build the same way"
    assert text in second


# -- qemu ----------------------------------------------------------------------

@pytest.fixture
def qemu_files(tmp_path):
    (tmp_path / "app.elf").write_bytes(b"ELF")
    qemu = tmp_path / "qemu-system-riscv64"
    qemu.write_text("#!/bin/sh\n")
    qemu.chmod(0o755)
    (tmp_path / "fw.elf").write_bytes(b"FW")
    (tmp_path / "sd.img").write_bytes(b"SD")
    return tmp_path


def _qemu_command(files: Path, config):
    from fim.core.qemu_controller import QEMUController, qemu_kwargs_from_config
    controller = QEMUController(elf_path=str(files / "app.elf"),
                                qemu_binary=str(files / "qemu-system-riscv64"),
                                **qemu_kwargs_from_config(config, "virt", "rv64"))
    return " ".join(controller._build_qemu_command())


def _with(base, key, value, files):
    if value is None:
        return dict(base)
    if key in ("sd_image_path", "guest_uart_serial"):
        value = str(files / value)
    return {**base, key: value}


@pytest.mark.parametrize("key", _probes("qemu"))
def test_a_qemu_setting_reaches_the_kernel_boot_command(qemu_files, key):
    _, a, b, text, *base = PROBED[key]
    base = base[0] if base else {}
    first = _qemu_command(qemu_files, _with({}, key, a, qemu_files))
    second = _qemu_command(qemu_files, _with({}, key, b, qemu_files))
    assert first != second and text in second


@pytest.mark.parametrize("key", _probes("qemu_firmware"))
def test_a_qemu_setting_reaches_the_firmware_boot_command(qemu_files, key):
    _, a, b, text, *base = PROBED[key]
    base = base[0] if base else {}
    base = {"firmware_path": str(qemu_files / "fw.elf"), "firmware_entry": "0x80000000"}
    first = _qemu_command(qemu_files, _with(base, key, a, qemu_files))
    second = _qemu_command(qemu_files, _with(base, key, b, qemu_files))
    assert first != second and text in second


# -- gem5 ----------------------------------------------------------------------

def _gem5_argv(tmp_path, monkeypatch, config):
    from fim.core import gem5_controller
    from fim.core.gem5_controller import FaultSpec, GEM5Controller
    from fim.core.gem5_launch import gem5_launch
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "FIM_GEM5_LD_PATH"):
        monkeypatch.delenv(var, raising=False)
    seen = []

    def record(cmd, *a, **k):
        seen.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", record)
    # A native binary that exists, unless the probe names its own path.
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    full = {"gem5_binary": str(binary), "inject_config": "/c/fim_inject.py", **config}
    if full["gem5_binary"] != str(binary):
        # a probed binary path: make it exist so the controller runs natively
        Path(full["gem5_binary"]).parent.mkdir(parents=True, exist_ok=True)
    controller = GEM5Controller(**gem5_launch(full).controller_kwargs())
    controller.run_injection(
        benchmark_elf=str(tmp_path / "app.elf"), checkpoint_dir="",
        fault_spec=FaultSpec(target_type="register", target_name="a0", fault_model="bit_flip",
                             fault_mask=1, instruction_count=10),
        output_dir=str(tmp_path / "out"))
    assert len(seen) == 1, seen
    return seen[0]


@pytest.mark.parametrize("key", _probes("gem5"))
def test_a_gem5_setting_reaches_the_gem5_command(tmp_path, monkeypatch, key):
    _, a, b, text, *base = PROBED[key]
    base = base[0] if base else {}
    if key == "gem5_binary":
        a, b = str(tmp_path / a.lstrip("/")), str(tmp_path / b.lstrip("/"))
        text = b
        for p in (a, b):
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_text("")
    first = _gem5_argv(tmp_path, monkeypatch, {key: a} if a is not None else {})
    second = _gem5_argv(tmp_path, monkeypatch, {key: b})
    assert first != second, f"{key}: {a!r} and {b!r} launch gem5 the same way"
    assert text in second, second


# -- the Settings still without a probe -----------------------------------------

def test_the_probed_settings_are_counted():
    """A record of how many Settings are probed. It may only grow."""
    assert len(PROBED) >= 31, sorted(PROBED)


# -- gem5, through the controller ------------------------------------------------

def _gem5_run_argv(tmp_path, monkeypatch, config):
    """The argv of one register injection through Gem5SimulatorController
    (setup, inject, continue_and_wait), subprocess.run recorded."""
    from fim.core import gem5_controller
    from fim.core.gem5_simulator import Gem5SimulatorController
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "FIM_GEM5_LD_PATH"):
        monkeypatch.delenv(var, raising=False)
    seen = []

    def record(cmd, *a, **k):
        seen.append(" ".join(map(str, cmd)))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", record)
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    sim = Gem5SimulatorController()
    sim.setup({"gem5_binary": str(binary), "inject_config": "/c/fim_inject.py",
               "simulator_backend": "gem5", "fault_target": "register",
               "output_dir": str(tmp_path / "out"), **config})
    sim.inject_register_fault("a0", 1, instruction_count=10)
    sim.continue_and_wait(timeout=5)
    assert len(seen) == 1, seen
    return seen[0]


@pytest.mark.parametrize("key", _probes("gem5_run"))
def test_a_gem5_setting_reaches_the_command_through_the_controller(tmp_path, monkeypatch, key):
    _, a, b, text, *base = PROBED[key]
    base = base[0] if base else {}
    first = _gem5_run_argv(tmp_path, monkeypatch, {**base, **({key: a} if a is not None else {})})
    second = _gem5_run_argv(tmp_path, monkeypatch, {**base, key: b})
    assert first != second, f"{key}: {a!r} and {b!r} launch gem5 the same way"
    assert text in second, second
