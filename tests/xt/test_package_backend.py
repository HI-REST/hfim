# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ask the package what it is.

The manifest's `backends:` decides whether a package runs QEMU, in the
golden run and in the campaign, not its name: the XuanTie package
(hfim-sim-qemu-xuantie) does not end in "qemu", and a name test would run
a campaign pinning it on whatever QEMU toolchains.json named.

The benchmark's compiler is the one the pinned package declares
(sdk.toolchains), inside its image in the docker form, not a host PATH
lookup that differs per machine, and the Build Record says so.
"""
import os
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from fim.core import simulator_manifest as sm

ROOT = Path(__file__).resolve().parents[2]


def _register(home: Path, name: str, version: str, backends, **extra) -> Path:
    """A docker-form package named `name` in the registry under `home`."""
    manifest = {
        "name": name, "version": version, "core": ">=1.0,<2",
        "backends": list(backends),
        "archs": {"riscv64": {"machine": "virt", "cpu": "c906fdv"}},
        "runtime": {"docker": {
            "image": f"{name}:{version}",
            "binary": {"riscv64": "/opt/acme/bin/qemu-system-riscv64"},
            "gdb": "/usr/bin/gdb-multiarch",
            "plugins": {"icount_breakpoint": "/opt/acme/lib/libicount_breakpoint.so"},
            "root": "/opt/acme",
        }},
    }
    manifest.update(extra)
    d = home / "simulators" / name / version
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    return d


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(h))
    # HFIM_SIM_QEMU too: a test that resolves a native hfim-sim-qemu before
    # this one leaves its root exported, and the registry here is not read.
    for var in ("HFIM_RUNTIME", "RISCV_CC", "HFIM_SIM_ACME_EMU", "HFIM_SIM_QEMU"):
        monkeypatch.delenv(var, raising=False)
    return h


# -- the manifest decides -----------------------------------------------------

def test_a_package_drives_the_backends_its_manifest_declares(home):
    _register(home, "acme-emu", "1.0.0", ["qemu"])
    sim = sm.resolve_simulator({"simulator": "acme-emu@1.0.0"}, "1.13.0")
    assert sim.drives("qemu") and not sim.drives("gem5")


def test_a_name_ending_in_qemu_proves_nothing(home):
    _register(home, "hfim-sim-qemu", "9.2.3", [])
    sim = sm.resolve_simulator({"simulator": "hfim-sim-qemu@9.2.3"}, "1.13.0")
    assert not sim.drives("qemu")


def test_no_code_decides_a_backend_from_a_package_name():
    pattern = re.compile(r'\.name\.endswith\("(qemu|gem5)"\)|\.name == "hfim-sim')
    hits = [f"{p.relative_to(ROOT)}:{n}" for p in (ROOT / "fim").rglob("*.py")
            for n, line in enumerate(p.read_text().splitlines(), 1) if pattern.search(line)]
    assert hits == []


# -- the golden run -----------------------------------------------------------

def _golden(tmp_path, config):
    from fim.scripts.run_golden import GoldenRunner
    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELF")
    runner = GoldenRunner(benchmark="app", elf_path=str(elf), output_dir=str(tmp_path / "out"),
                          qemu_binary="/nowhere/qemu-from-toolchains-json",
                          gdb_binary="/nowhere/gdb")
    runner.config = config
    return runner


@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_the_golden_takes_its_qemu_from_a_package_named_anything(
        _elf, _ckpt, _gdb, qemu_cls, home, tmp_path):
    _register(home, "acme-emu", "1.0.0", ["qemu"])
    runner = _golden(tmp_path, {"simulator": "acme-emu@1.0.0"})
    runner._initialize_controllers()
    assert runner.qemu_binary == "/opt/acme/bin/qemu-system-riscv64"
    assert runner.docker_image == "acme-emu:1.0.0"
    assert runner.gdb_binary == "/usr/bin/gdb-multiarch"
    assert runner._icount_plugin_override == "/opt/acme/lib/libicount_breakpoint.so"
    assert qemu_cls.call_args.kwargs.get("cpu") == "c906fdv"


@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_the_golden_refuses_a_package_that_does_not_declare_qemu(
        _elf, _ckpt, _gdb, qemu_cls, home, tmp_path):
    from fim.scripts.run_golden import GoldenRunError
    _register(home, "hfim-sim-qemu", "9.2.3", ["gem5"])
    runner = _golden(tmp_path, {"simulator": "hfim-sim-qemu@9.2.3"})
    with pytest.raises(GoldenRunError, match="not qemu"):
        runner._initialize_controllers()
    qemu_cls.assert_not_called()


# -- the campaign -------------------------------------------------------------

def _campaign(tmp_path, simulator, **extra):
    from fim.campaigns.base_campaign import BaseCampaign

    class Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "x10")

    elf = tmp_path / "build" / "app" / "bin" / "app.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"\x7fELF")
    cfg = tmp_path / "campaign.yaml"
    cfg.write_text(yaml.safe_dump({
        "benchmark": "app", "simulator": simulator, "injection_mode": "timer",
        "seed": 1, "num_injections": 1, "target_types": ["register"],
        "target_registers": ["x10"], "fault_model": "single_bit_flip", "timeout": 10,
        "output_dir": "results", "elf_path": str(elf), **extra}))
    return Campaign(str(cfg))


@patch("fim.campaigns.base_campaign.QEMUController")
@patch("fim.campaigns.base_campaign.GDBController")
@patch("fim.campaigns.base_campaign.CheckpointManager")
def test_the_campaign_takes_its_qemu_from_a_package_named_anything(
        _ckpt, _gdb, qemu_cls, home, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _register(home, "acme-emu", "1.0.0", ["qemu"])
    campaign = _campaign(tmp_path, "acme-emu@1.0.0")
    campaign.setup()
    kwargs = qemu_cls.call_args.kwargs
    assert kwargs.get("qemu_binary") == "/opt/acme/bin/qemu-system-riscv64"
    assert kwargs.get("cpu") == "c906fdv"
    assert campaign._qemu_docker_image == "acme-emu:1.0.0"


@patch("fim.campaigns.base_campaign.QEMUController")
@patch("fim.campaigns.base_campaign.GDBController")
@patch("fim.campaigns.base_campaign.CheckpointManager")
def test_the_campaign_refuses_a_package_that_does_not_declare_qemu(
        _ckpt, _gdb, qemu_cls, home, tmp_path, monkeypatch):
    from fim.campaigns.base_campaign import CampaignSetupError
    monkeypatch.chdir(tmp_path)
    _register(home, "hfim-sim-qemu", "9.2.3", [])
    campaign = _campaign(tmp_path, "hfim-sim-qemu@9.2.3")
    with pytest.raises(CampaignSetupError, match="not qemu"):
        campaign.setup()
    qemu_cls.assert_not_called()


# -- the compiler -------------------------------------------------------------

@pytest.fixture
def sdk(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    repo = RealRepo(tmp_path, monkeypatch, kind="sdk")
    repo.write_sdk("1.3.0")
    repo.manifest["backends"] = ["qemu"]
    repo.manifest["sdk"] = {"build_target": "qemu-bare",
                            "toolchains": {"riscv64": "riscv64-unknown-elf-gcc"}}
    repo.write_manifest()
    return repo


def _invocation(repo):
    svc = repo.svc()
    lc = svc.loader.load(repo.path())
    return svc, lc, svc.program.build_invocation(lc)


def _compiler_fp(svc, repo):
    record = svc.record("build", repo.request())
    return next(f.value for f in record.fingerprints if f.name == "compiler")


def test_the_build_uses_the_compiler_the_pinned_package_declares(sdk):
    svc, lc, view = _invocation(sdk)
    assert view.image == "hfim-sim-qemu:9.2.3"
    assert view.cc == "riscv64-unknown-elf-gcc"
    assert "--cc" in view.arguments and "riscv64-unknown-elf-gcc" in view.arguments
    assert svc.program.build_image(lc) == "hfim-sim-qemu:9.2.3"
    assert _compiler_fp(svc, sdk) == "image:sha256:image-1:riscv64-unknown-elf-gcc"


def test_a_rebuilt_image_changes_the_compiler_fingerprint(sdk):
    svc, _, _ = _invocation(sdk)
    before = _compiler_fp(svc, sdk)
    sdk.image_id = "sha256:image-2"
    assert _compiler_fp(sdk.svc(), sdk) != before


def test_the_operator_override_still_wins(sdk, monkeypatch):
    cc = sdk.bin / "riscv64-unknown-elf-gcc"
    monkeypatch.setenv("RISCV_CC", str(cc))
    svc, _, view = _invocation(sdk)
    assert view.image is None and view.cc == str(cc.resolve())
    assert _compiler_fp(svc, sdk) == svc.hasher.hash_file(cc.resolve())


def test_the_campaigns_build_toolchain_still_wins(sdk):
    sdk.campaign(build_toolchain="riscv64-unknown-elf-gcc")
    _, _, view = _invocation(sdk)
    assert view.image is None
    assert view.cc == str((sdk.bin / "riscv64-unknown-elf-gcc").resolve())


def test_a_package_that_declares_no_compiler_keeps_the_host_lookup(sdk):
    sdk.manifest.pop("sdk")
    sdk.write_manifest()
    _, _, view = _invocation(sdk)
    assert view.image is None
    assert view.cc == str((sdk.bin / "riscv64-unknown-elf-gcc").resolve())


def test_native_form_takes_the_compiler_from_the_package(sdk, monkeypatch):
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    cc = sdk.package / "bin" / "riscv64-unknown-elf-gcc"
    cc.write_text("#!/bin/sh\n# the package's own gcc\n")
    cc.chmod(0o755)
    _, _, view = _invocation(sdk)
    assert view.image is None and view.cc == str(cc.resolve())


def test_native_form_refuses_a_declared_compiler_it_cannot_find(sdk, monkeypatch):
    from fim.core.artifacts.inputs import BuildRefused
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(BuildRefused, match="riscv64-unknown-elf-gcc"):
        _invocation(sdk)


def test_the_build_runs_inside_the_image_as_this_user(sdk, monkeypatch):
    from fim import cli
    ran = {}
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, env=None: ran.setdefault("cmd", cmd) and MagicMock(returncode=0))
    bench = sdk.root / "benchmarks" / "app"
    import argparse
    rc = cli._build_local(argparse.Namespace(benchmark=str(bench), rest=["--arch", "riscv64"],
                                             env=None, image="hfim-sim-qemu:9.2.3"))
    cmd = ran["cmd"]
    assert rc == 0 and cmd[:3] == ["docker", "run", "--rm"]
    root = str(sdk.root.resolve())
    assert f"{root}:{root}" in cmd
    sdk_dir = str(sdk.sdk.resolve())
    assert f"{sdk_dir}:{sdk_dir}:ro" in cmd
    assert "--user" in cmd and cmd[cmd.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"
    i = cmd.index("hfim-sim-qemu:9.2.3")
    assert cmd[i + 1:] == [f"{sdk_dir}/build.sh", str(bench.resolve()), "--arch", "riscv64"]
