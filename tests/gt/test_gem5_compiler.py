# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A compiler that travels.

The gem5-se target builds a static Linux ELF with riscv64-linux-gnu-gcc.
hfim-sim-gem5 23.0.3 carries that cross compiler in its runtime image and
declares it under sdk.toolchains, as the XuanTie package declares its own,
and a gem5-se build runs inside that image: a Mac can build, and a host with
the bare-metal riscv64-unknown-elf-gcc first on PATH does not build with the
wrong one. A gem5 campaign
runs <b>_<arch>_gem5.elf, chosen by the build target, never because it
sorts first. hfim-sdk's SE shim defines fim_breakpoint, which hfim.h
declares.

The package and SDK checkouts are read from HFIM_SIM_GEM5_SRC and
HFIM_SDK_SRC, else beside this repository (a worktree's siblings
carry its suffix: hfim-gt beside hfim-sdk-gt).
"""

import argparse
import os
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from fim.utils.config import pick_benchmark_elf
from tests.gt.test_board_drives_gem5 import MANIFEST

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = "hfim-sim-gem5@23.0.3"


def _checkout(name: str, variable: str) -> Path:
    suffix = ROOT.name[len("hfim"):] if ROOT.name.startswith("hfim-") else ""
    candidates = ([Path(os.environ[variable])] if os.environ.get(variable) else []) + \
        [ROOT.parent / name, ROOT.parent / f"{name}{suffix}"]
    found = next((c for c in candidates if (c / "manifest.yaml").is_file()), None)
    assert found is not None, f"no {name} checkout at {candidates}; set {variable}"
    return found


@pytest.fixture(scope="module")
def gem5_package() -> Path:
    return _checkout("hfim-sim-gem5", "HFIM_SIM_GEM5_SRC")


@pytest.fixture(scope="module")
def sdk_checkout() -> Path:
    return _checkout("hfim-sdk", "HFIM_SDK_SRC")


# -- the package declares the compiler its image carries -------------------------------

@pytest.mark.maintainer
def test_the_package_declares_its_gem5_se_compiler(gem5_package):
    manifest = yaml.safe_load((gem5_package / "manifest.yaml").read_text())
    assert str(manifest["version"]) == "23.0.3"
    assert manifest["runtime"]["docker"]["image"] == "hfim-sim-gem5:23.0.3"
    assert manifest["sdk"] == {"build_target": "gem5-se",
                               "toolchains": {"riscv64": "riscv64-linux-gnu-gcc"}}


@pytest.mark.maintainer
def test_the_runtime_image_carries_that_compiler(gem5_package):
    dockerfile = (gem5_package / "Dockerfile").read_text()
    runtime = dockerfile[dockerfile.rindex("\nFROM "):]     # the image that is shipped
    install = re.search(r"apt-get install[^\n]*(\\\n[^\n]*)*", runtime)
    assert install, runtime
    assert {"gcc-riscv64-linux-gnu", "libc6-dev-riscv64-cross"} <= set(install.group(0).split())


# -- a gem5-se build runs in the pinned package's image, with its compiler --------------

@pytest.fixture
def repo(tmp_path, monkeypatch):
    """An SDK campaign repository whose gem5 campaign pins the package as
    declared in the test manifest, on a host whose PATH has the bare-metal gcc."""
    from tests.artifacts.realrepo import RealRepo
    r = RealRepo(tmp_path, monkeypatch, kind="sdk")
    r.write_sdk("1.5.0")
    entry = r.home / "simulators" / "hfim-sim-gem5" / "23.0.3"
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(yaml.safe_dump(MANIFEST))
    monkeypatch.delenv("HFIM_SIM_GEM5", raising=False)
    r.campaign("c", simulator=PACKAGE, simulator_backend="gem5", qemu_machine=None,
               num_cores=None, injection_mode=None)
    return r


def _invocation(repo):
    svc = repo.svc()
    lc = svc.loader.load(repo.path())
    return svc, lc, svc.program.build_invocation(lc)


def test_the_build_targets_gem5_se_with_the_packages_compiler_in_its_image(repo):
    assert (repo.bin / "riscv64-unknown-elf-gcc").is_file()      # the wrong one, first
    svc, lc, view = _invocation(repo)
    assert (view.target, view.cc, view.image) == (
        "gem5-se", "riscv64-linux-gnu-gcc", "hfim-sim-gem5:23.0.3")
    args = view.arguments
    assert args[args.index("--target") + 1] == "gem5-se"
    assert args[args.index("--cc") + 1] == "riscv64-linux-gnu-gcc"
    assert svc.program.build_image(lc) == "hfim-sim-gem5:23.0.3"
    record = svc.record("build", repo.request())
    compiler = next(f.value for f in record.fingerprints if f.name == "compiler")
    assert compiler == "image:sha256:image-1:riscv64-linux-gnu-gcc"


def test_the_build_runs_inside_the_image(repo, monkeypatch):
    from fim import cli
    _, _, view = _invocation(repo)
    ran = {}
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, env=None: ran.setdefault("cmd", cmd) and MagicMock(returncode=0))
    bench = repo.root / "benchmarks" / "app"
    rc = cli._build_local(argparse.Namespace(benchmark=str(bench), rest=list(view.arguments),
                                             env=None, image=view.image))
    cmd = ran["cmd"]
    assert rc == 0 and cmd[:3] == ["docker", "run", "--rm"]
    i = cmd.index("hfim-sim-gem5:23.0.3")
    assert cmd[i + 1:i + 3] == [f"{repo.sdk.resolve()}/build.sh", str(bench.resolve())]
    assert cmd[cmd.index("--cc") + 1] == "riscv64-linux-gnu-gcc"


def test_a_compiler_declared_for_another_target_builds_no_gem5_se_elf(repo):
    """A package's compiler is for the build target it declares: a
    bare-metal gcc never builds the gem5-se Linux ELF."""
    entry = repo.home / "simulators" / "hfim-sim-gem5" / "23.0.3" / "manifest.yaml"
    manifest = yaml.safe_load(entry.read_text())
    manifest["sdk"] = {"build_target": "qemu-bare",
                       "toolchains": {"riscv64": "riscv64-unknown-elf-gcc"}}
    entry.write_text(yaml.safe_dump(manifest))
    _, _, view = _invocation(repo)
    assert view.image is None
    assert view.cc == str((repo.bin / "riscv64-unknown-elf-gcc").resolve())


# -- the ELF a gem5 campaign runs ---------------------------------------------------------

STRAY = ["b/fib_riscv64.elf", "b/fib_riscv64_gem5.elf"]


def test_the_pick_follows_the_build_target_not_the_sort_order():
    assert sorted(STRAY)[0] == "b/fib_riscv64.elf"                # what sorted() gave
    assert pick_benchmark_elf("fib", STRAY, "riscv64", "gem5") == "b/fib_riscv64_gem5.elf"
    assert pick_benchmark_elf("fib", STRAY, "riscv64", "gem5-ruby") == "b/fib_riscv64_gem5.elf"
    assert pick_benchmark_elf("fib", STRAY, "riscv64", "qemu") == "b/fib_riscv64.elf"
    assert pick_benchmark_elf("fib", ["b/fib_riscv64.elf"], "riscv64", "gem5") is None


@pytest.fixture
def builds(repo):
    """benchmarks/app/build with both builds: the gem5-se one and a stray
    bare-metal one that sorts first."""
    out = repo.root / "benchmarks" / "app" / "build"
    out.mkdir(parents=True, exist_ok=True)
    for name in ("app_riscv64.elf", "app_riscv64_gem5.elf"):
        (out / name).write_bytes(b"\x7fELF " + name.encode())
    return out


def test_the_campaign_runs_the_gem5_se_build(repo, builds):
    from fim.campaigns.base_campaign import BaseCampaign

    class Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "x10")

    assert Campaign(str(repo.path()))._resolve_elf_path() == str(builds / "app_riscv64_gem5.elf")


def test_the_golden_and_its_record_measure_the_gem5_se_build(repo, builds, monkeypatch):
    from fim import cli
    from fim.scripts import run_golden
    measured = []
    monkeypatch.setattr(run_golden, "_measure_keyed",
                        lambda args, elf, logger: measured.append(elf) or 0)
    monkeypatch.setattr(sys, "argv", ["run_golden", "app", "--config", str(repo.path()),
                                      "--backend", "gem5"])
    assert run_golden.main() == 0
    assert measured == [str(builds / "app_riscv64_gem5.elf")]
    assert cli._benchmark_elf("app", None, "riscv64", "gem5", repo.root) == \
        builds / "app_riscv64_gem5.elf"
    svc = repo.svc()
    files = svc.outputs.files(svc.loader.load(repo.path()))
    assert Path(files["program_elf"]) == builds / "app_riscv64_gem5.elf"


# -- hfim-sdk: the SE shim defines fim_breakpoint ------------------------------------------

@pytest.mark.maintainer
def test_the_se_shim_defines_fim_breakpoint(sdk_checkout):
    assert re.search(r"^void fim_breakpoint\(void\);", (sdk_checkout / "include" /
                                                       "hfim.h").read_text(), re.M)
    shim = (sdk_checkout / "src" / "fim_instrumentation_se.c").read_text()
    assert re.search(r"__attribute__\(\(noinline\)\) void fim_breakpoint\(void\) \{", shim)
    assert "#include \"hfim.h\"" in shim
    manifest = yaml.safe_load((sdk_checkout / "manifest.yaml").read_text())
    assert tuple(int(p) for p in str(manifest["version"]).split(".")) >= (1, 5, 0)


# -- hfim build names no campaign and builds as one of the template would ------------------

def _hfim_build(repo, monkeypatch, *rest):
    from fim import cli
    ran = {}
    monkeypatch.setattr(cli.subprocess, "run",
                        lambda cmd, **kw: (cmd[0] == "git" or ran.setdefault("cmd", cmd))
                        and MagicMock(returncode=0, stdout=""))
    monkeypatch.setattr(cli, "_core_refused", lambda start: False)
    rc = cli.main(["build", "--local", str(repo.root / "benchmarks" / "app"), *rest])
    return rc, ran["cmd"]


@pytest.fixture
def pinned(repo):
    repo.template.pop("build", None)
    repo.template["simulator"] = PACKAGE
    repo.write_template()
    return repo


def test_hfim_build_uses_the_pinned_packages_image_and_target(pinned, monkeypatch):
    rc, cmd = _hfim_build(pinned, monkeypatch, "--optflag", "O2")
    assert rc == 0 and cmd[:3] == ["docker", "run", "--rm"] and "hfim-sim-gem5:23.0.3" in cmd
    assert cmd[cmd.index("--target") + 1] == "gem5-se"
    assert cmd[cmd.index("--cc") + 1] == "riscv64-linux-gnu-gcc"
    assert cmd[-2:] == ["--optflag", "O2"]          # the command line's comes last and wins


def test_hfim_build_with_its_own_target_is_left_alone(pinned, monkeypatch):
    rc, cmd = _hfim_build(pinned, monkeypatch, "--target", "qemu-bare")
    assert rc == 0 and cmd[0].endswith("build.sh") and "--cc" not in cmd


def test_hfim_build_says_that_the_pinned_package_is_missing(pinned, monkeypatch, capsys):
    import shutil
    shutil.rmtree(pinned.home / "simulators" / "hfim-sim-gem5")
    rc, cmd = _hfim_build(pinned, monkeypatch)
    assert rc == 0 and cmd[0].endswith("build.sh")
    assert "hfim setup" in capsys.readouterr().out


def test_doctor_names_a_missing_compiler(pinned, monkeypatch):
    """A package that brings no compiler (hfim-sim-rtl) needs the host's, and
    Debian's linux-gnu gcc cannot build rv32i."""
    from fim.core.artifacts.adapters.sdk import missing_compiler
    from fim.core.configuration.template_pins import template_pins
    assert missing_compiler(template_pins(pinned.root), pinned.sdk) is None
    entry = pinned.home / "simulators" / "hfim-sim-gem5" / "23.0.3" / "manifest.yaml"
    manifest = yaml.safe_load(entry.read_text())
    del manifest["sdk"]
    entry.write_text(yaml.safe_dump(manifest))
    pinned.template["startup"] = {"arch": "riscv32"}
    pinned.write_template()
    monkeypatch.delenv("RISCV_CC", raising=False)
    tools = pinned.tmp / "only-linux-gnu"
    tools.mkdir()
    gcc = tools / "riscv64-linux-gnu-gcc"
    gcc.write_text("#!/bin/sh\n")
    gcc.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    said = missing_compiler(template_pins(pinned.root), pinned.sdk)
    assert "riscv32" in said and "gcc-riscv64-unknown-elf" in said
