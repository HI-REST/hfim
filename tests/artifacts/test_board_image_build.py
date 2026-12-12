# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gem5 full-system platform (gem5_platform) boots a board image, which
hfim-sdk has no target for: its SE target makes a static Linux ELF. The
plan reuses the image the campaign names and never runs an SDK build in
its place; without the image it refuses with the reason."""

from fim.cli import _prepare_campaign

D1 = dict(simulator_backend="gem5", gem5_platform="d1", simulator=None,
          qemu_machine=None, num_cores=1, injection_mode="timer",
          golden_config="golden_d1.py", inject_config="inject_d1.py",
          elf_path="benchmarks/app/build/app_riscv64.elf")


def _recording_sdk(sdk):
    log = sdk.tmp / "build-args.txt"
    (sdk.sdk / "build.sh").write_text(
        "#!/bin/sh\n"
        f"echo \"$@\" >> {log}\n"
        "mkdir -p \"$1/build\" && printf ELF > \"$1/build/app_riscv64_gem5.elf\"\n")
    return log


def test_a_board_image_is_used_as_given(sdk):
    log = _recording_sdk(sdk)
    sdk.campaign(**D1)
    sdk.write("benchmarks/app/build/app_riscv64.elf", "board image")
    assert _prepare_campaign(str(sdk.path()), build=True, golden=True, build_only=True) == 0
    assert not log.exists(), log.read_text()
    kinds = sdk.kinds(allow_build=True)
    assert kinds["build"] == "reuse"


def test_a_missing_board_image_is_refused_with_the_reason(sdk, capsys):
    log = _recording_sdk(sdk)
    sdk.campaign(**D1)
    assert _prepare_campaign(str(sdk.path()), build=True, golden=True, build_only=True) == 1
    assert not log.exists(), log.read_text()
    plan = sdk.plan(allow_build=True)
    refused = [a for a in plan.actions if a.kind == "refuse"]
    assert refused and "gem5_platform d1" in refused[0].verdict.note


def test_the_build_target_names_the_platform(sdk):
    sdk.campaign(**D1)
    svc = sdk.svc()
    lc = svc.loader.load(sdk.path())
    assert svc.program.build_target(lc) == "riscv64-gem5-d1"
    assert svc.program.build_command(lc) is None


def test_se_keeps_the_sdk_gem5_se_build(sdk):
    log = _recording_sdk(sdk)
    sdk.campaign(simulator_backend="gem5", simulator=None, qemu_machine=None,
                 num_cores=1, injection_mode="timer")
    assert _prepare_campaign(str(sdk.path()), build=True, golden=True, build_only=True) == 0
    assert log.read_text().split()[1:5] == ["--arch", "riscv64", "--target", "gem5-se"]
