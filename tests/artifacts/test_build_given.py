# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""build.sh as a function of its arguments.

From hfim-sdk 1.3 core runs build.sh with --settings-given: every Build
Setting (with build.sh's defaults stated), the compiler the Toolchain
fingerprint found (--cc) and the boot layer (--startup) are arguments, and
the Build runs without OPTFLAG, RISCV_CC, AARCH64_CC and HFIM_STARTUP. The
Build Record's command stays the Settings the files state, so no Record Key
moves for a campaign that sets nothing in the environment.

The last tests run the real hfim-sdk build.sh (the checkout beside this
repository, or HFIM_SDK_SOURCE) with --print-settings, which needs no
compiler. hfim-sdk 1.4 reads no fim.yaml: run by hand it builds with its
defaults whatever a benchmark directory holds, the same as core's Build of
a campaign that states no Build Setting, and what an included file states
reaches it as arguments. Without that checkout the tests are skipped.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from fim.core.artifacts.adapters.sdk import (BUILD_ENVIRONMENT_OVERRIDES, BuildInvocation,
                                             build_settings, find_compiler)
from fim.core.artifacts.inputs import LoadedCampaign

ROOT = Path(__file__).resolve().parents[2]
REAL_SDK = Path(os.environ.get("HFIM_SDK_SOURCE", ROOT.parent / "hfim-sdk"))


def _view(sdk):
    svc = sdk.svc()
    return svc, svc.program.build_invocation(svc.loader.load(sdk.path()))


def test_core_states_every_input(sdk):
    sdk.write_sdk("1.3.0")
    sdk.campaign(build_runtime="newlib")
    svc, view = _view(sdk)
    cc = str(find_compiler(sdk.sdk, "riscv64", None))
    assert view.given
    assert view.arguments == ["--arch", "riscv64", "--target", "qemu-bare", "--settings-given",
                              "--optflag", "O1", "--runtime", "newlib", "--cc", cc,
                              "--startup", str(sdk.root / "startup" / "riscv64")]
    # The Record names what the files state; the compiler enters by content.
    assert view.recorded_arguments == ["--arch", "riscv64", "--target", "qemu-bare",
                                       "--runtime", "newlib"]
    record = svc.record("build", sdk.request())
    compiler = [f for f in record.fingerprints if f.name == "compiler"][0]
    assert compiler.value == svc.hasher.hash_file(Path(cc))


def test_the_build_runs_without_the_overriding_variables(sdk, monkeypatch):
    sdk.write_sdk("1.3.0")
    for var in BUILD_ENVIRONMENT_OVERRIDES:
        monkeypatch.setenv(var, "/somewhere" if var != "OPTFLAG" else "O2")
    monkeypatch.setenv("RISCV_CC", str(sdk.bin / "riscv64-unknown-elf-gcc"))
    _, view = _view(sdk)
    env = view.environment()
    assert not set(BUILD_ENVIRONMENT_OVERRIDES) & set(env)
    # OPTFLAG with no file stating build_optflag is the Operator Override:
    # it reaches build.sh as an argument.
    assert view.arguments[view.arguments.index("--optflag") + 1] == "O2"


def test_an_sdk_1_2_gets_the_fingerprinted_compiler_in_its_variable(sdk, monkeypatch):
    sdk.write_sdk("1.2.0")
    monkeypatch.setenv("HFIM_STARTUP", "/elsewhere")
    _, view = _view(sdk)
    env = view.environment()
    assert not view.given and "--settings-given" not in view.arguments
    assert env["RISCV_CC"] == str(find_compiler(sdk.sdk, "riscv64", None))
    assert "HFIM_STARTUP" not in env and "--startup" in view.arguments


def test_an_sdk_older_than_the_options_is_recorded_as_such(sdk):
    sdk.write_sdk("1.1.0")
    svc, view = _view(sdk)
    assert view.legacy_sdk and view.environment() is None
    record = svc.record("build", sdk.request())
    assert ("build_mode", "legacy-sdk") in [(f.name, f.value) for f in record.fingerprints]


FORMS = [
    None,
    "build_optflag: O2\n",
    'build_optflag: "-O2"  # as SOFIA builds it\n',
    "build_optflag: 'Os'\n",
    "build_optflag: O3   \n",
    "build_runtime: newlib\n",
    "build_optflag: Og\nbuild_runtime: newlib\nbuild_toolchain: xpack-riscv\n",
    "observable_outputs:\n  build_optflag: O3\n",
]


def _real_sdk():
    if not (REAL_SDK / "build.sh").is_file():
        pytest.skip(f"no hfim-sdk checkout at {REAL_SDK} (set HFIM_SDK_SOURCE)")
    manifest = yaml.safe_load((REAL_SDK / "manifest.yaml").read_text()) or {}
    if tuple(int(p) for p in str(manifest.get("version", "0")).split(".")[:2]) < (1, 4):
        pytest.skip(f"hfim-sdk at {REAL_SDK} is {manifest.get('version')}; these tests need "
                    f"1.4, which reads no fim.yaml (set HFIM_SDK_SOURCE)")
    return REAL_SDK


def _printed(sdk: Path, bench: Path, *args: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in BUILD_ENVIRONMENT_OVERRIDES}
    out = subprocess.run(["bash", str(sdk / "build.sh"), str(bench), *args, "--print-settings"],
                         capture_output=True, text=True, env=env, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _defaults(core: dict) -> dict:
    return {"optflag": core.get("build_optflag", "O1"),
            "runtime": core.get("build_runtime", "nostdlib"),
            "toolchain": core.get("build_toolchain", "")}


@pytest.mark.parametrize("form", FORMS)
def test_build_sh_by_hand_builds_as_a_campaign_stating_nothing(tmp_path, form):
    """Whatever a benchmark directory holds, build.sh by hand takes no
    setting from it, and builds what core builds for a campaign that states
    no Build Setting."""
    sdk = _real_sdk()
    bench = tmp_path / "benchmarks" / "b"
    bench.mkdir(parents=True)
    (bench / "main.c").write_text("int main(void) { return 0; }\n")
    if form is not None:
        (bench / "fim.yaml").write_text(form)
    lc = LoadedCampaign(path=tmp_path / "c.yaml", root=tmp_path, benchmark="b", config={})
    printed = _printed(sdk, bench)
    assert {k: printed[k] for k in ("optflag", "runtime", "toolchain")} == \
        _defaults(build_settings(lc))


@pytest.mark.parametrize("form", [f for f in FORMS if f and f.startswith("build_")])
def test_build_sh_takes_what_an_included_file_states(tmp_path, monkeypatch, form):
    """A Build Setting an included file states reaches build.sh
    as the argument core resolves it to."""
    from fim.core.configuration.groups import settings_only
    from fim.core.configuration.schema import BUILD_SETTINGS
    from fim.utils.config import load_config
    sdk = _real_sdk()
    monkeypatch.chdir(tmp_path)
    for var in BUILD_ENVIRONMENT_OVERRIDES:
        monkeypatch.delenv(var, raising=False)
    bench = tmp_path / "benchmarks" / "b"
    bench.mkdir(parents=True)
    (bench / "main.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "hfim.yaml").write_text("template: t\n")
    shared = tmp_path / "campaigns" / "b" / "b.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text("benchmark: b\n" + form)
    (tmp_path / "campaigns" / "c.yaml").write_text(yaml.safe_dump({
        "include": "b/b.yaml", "seed": 1, "num_injections": 1, "fault": "register",
        "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": 10}))
    loaded = load_config(str(tmp_path / "campaigns" / "c.yaml"))
    lc = LoadedCampaign(path=tmp_path / "campaigns" / "c.yaml", root=tmp_path, benchmark="b",
                        config=settings_only(loaded))
    core = build_settings(lc)
    assert core, form
    args = [a for key, value in core.items() for a in (BUILD_SETTINGS[key], value)]
    printed = _printed(sdk, bench, *args)
    assert {k: printed[k] for k in ("optflag", "runtime", "toolchain")} == _defaults(core)
