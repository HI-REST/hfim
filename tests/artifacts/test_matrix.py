# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The coverage matrix: one test per Input that can change.

Each test changes one Input in a campaign repository and asserts what the
Preparation Plan decides. `repo`/`svc` drive the service through in-memory
adapters; `real`/`sdk` go through the adapters hfim uses
(fim.core.artifacts.adapters), with the machine faked at its edge.
"""
from pathlib import Path

import pytest

from fim.core.artifacts import CheckpointRefused, PlanRequest
from tests.artifacts.conftest import keys, kinds


def _ready(repo, svc, name="c"):
    repo.build(svc, name)
    return repo.measure(svc, name)


def _checkpointed(repo, svc):
    """A campaign with a Checkpoint Setting, built, measured and with its
    Checkpoint published."""
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _ready(repo, svc)
    req = repo.request()
    golden = svc.record("golden", req)
    ck = svc.record("checkpoint", req)
    return svc.store.publish_checkpoint(
        "zephyr_pi", golden.key, ck, lambda d: (d / "snapshot.qcow2").write_bytes(b"QFI"))


def _all_reuse(plan_kinds):
    return all(action == "reuse" for action in plan_kinds.values())


# -- Program (P) -------------------------------------------------------------

def test_source_edit_rebuilds(repo, svc):
    _ready(repo, svc)
    repo.write("benchmarks/zephyr_pi/src/main.c", "int main(void) { return 1; }\n")
    assert kinds(svc, repo) == {"build": "build", "golden": "measure_golden"}


def test_shared_source_rebuilds(repo, svc):
    _ready(repo, svc)
    repo.write("benchmarks/common/fim_zephyr.c", "void fim_exit(int c) { for (;;); }\n")
    assert kinds(svc, repo) == {"build": "build", "golden": "measure_golden"}


def test_sdk_runtime_rebuilds(sdk):
    sdk.ready()
    (sdk.sdk / "src" / "fim_instrumentation.c").write_text("void fim_init(void) { }\n/* v2 */\n")
    assert sdk.kinds()["build"] == "build"


def test_repo_startup_rebuilds(sdk):
    sdk.write("startup/riscv64/start.S", "_start: j main\n")
    sdk.ready()
    assert _all_reuse(sdk.kinds())
    sdk.write("startup/riscv64/start.S", "_start: la sp, _stack\n j main\n")
    assert sdk.kinds()["build"] == "build"


def test_build_option_rebuilds(sdk):
    sdk.write_sdk("1.2.0")
    sdk.ready()
    shared = sdk.root / "campaigns" / "app" / "app.yaml"
    shared.write_text(shared.read_text() + "build_optflag: O2\n")
    assert sdk.kinds()["build"] == "build"


def test_optflag_env_rebuilds(sdk, monkeypatch):
    sdk.ready()
    monkeypatch.setenv("OPTFLAG", "Og")
    assert sdk.kinds()["build"] == "build"


def test_compiler_change_rebuilds(sdk):
    sdk.ready()
    (sdk.bin / "riscv64-unknown-elf-gcc").write_text("#!/bin/sh\n# gcc 14.1\n")
    assert sdk.kinds()["build"] == "build"


def test_target_has_own_record(sdk):
    sdk.campaign("a64", arch="aarch64")
    svc_c, svc_a = sdk.svc("c"), sdk.svc("a64")
    lc_c = svc_c.loader.load(sdk.path("c"))
    lc_a = svc_a.loader.load(sdk.path("a64"))
    target_c, target_a = svc_c.program.build_target(lc_c), svc_a.program.build_target(lc_a)
    assert target_c != target_a
    build_dir = svc_c.outputs.build_dir(lc_c)
    rec_c = svc_c.record("build", sdk.request("c"))
    rec_a = svc_a.record("build", sdk.request("a64"))
    svc_c.store.publish_build_record(build_dir, target_c, rec_c)
    svc_a.store.publish_build_record(build_dir, target_a, rec_a)
    assert rec_c.key != rec_a.key
    assert svc_c.store.build_record(build_dir, target_c) == rec_c
    assert svc_a.store.build_record(build_dir, target_a) == rec_a


def test_build_command_rebuilds(real):
    real.ready()
    real.template["build"] = "tools/build_all.sh --jobs 4"
    real.write_template()
    assert real.kinds()["build"] == "build"


def test_build_image_rebuilds(real):
    real.ready()
    real.write("tools/Dockerfile.build", "FROM debian:trixie-slim\n")
    assert real.kinds()["build"] == "build"


def test_sdk_version_rebuilds(sdk):
    sdk.ready()
    sdk.write_sdk("1.1.0")
    assert sdk.kinds()["build"] == "build"


def test_arch_own_golden(repo, svc):
    repo.campaign("rv32", arch="riscv32")
    assert keys(svc, repo, "rv32")["golden"] != keys(svc, repo, "c")["golden"]


# -- Execution Setup (E) -----------------------------------------------------

def test_elf_new_golden(repo, svc):
    _ready(repo, svc)
    (repo.root / "build/zephyr_pi/zephyr.elf").write_bytes(b"ELF relinked")
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_firmware_new_golden(repo, svc):
    old = _checkpointed(repo, svc)
    (repo.root / "build/zephyr_pi/hss.elf").write_bytes(b"HSS-2")
    k = kinds(svc, repo)
    assert k["build"] == "reuse" and k["golden"] == "measure_golden"
    assert k["checkpoint"] == "take_checkpoint"
    with pytest.raises(CheckpointRefused):
        svc.verify_checkpoint(repo.request(), old)


def test_boot_image_new_golden(repo, svc):
    _ready(repo, svc)
    (repo.root / "build/zephyr_pi/sd.img").write_bytes(b"GPT-2")
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_firmware_entry_new_golden(repo, svc):
    _ready(repo, svc)
    repo.campaign(firmware_entry="0x20220000")
    assert kinds(svc, repo) == {"build": "reuse", "golden": "measure_golden"}


@pytest.mark.parametrize("key, value", [("num_cores", 4), ("qemu_machine", "sifive_u"),
                                        ("qemu_memory", "2G"), ("qemu_cpu", "rv64")])
def test_machine_shape_new_golden(repo, svc, key, value):
    _ready(repo, svc)
    repo.campaign(**{key: value})
    assert kinds(svc, repo) == {"build": "reuse", "golden": "measure_golden"}


def test_qemu_args_new_golden(repo, svc):
    old = _checkpointed(repo, svc)
    repo.campaign(qemu_args=["-icount", "shift=1"])
    assert kinds(svc, repo)["golden"] == "measure_golden"
    with pytest.raises(CheckpointRefused):
        svc.verify_checkpoint(repo.request(), old)


def test_board_timing_new_golden(real):
    real.ready()
    real.board["emulation"]["timing"] = "icount"
    real.write_board()
    k = real.kinds()
    assert k["build"] == "reuse" and k["golden"] == "measure_golden"


def test_exit_device_new_golden(real):
    real.ready()
    real.board["emulation"]["exit_device"] = "sifive_test"
    real.write_board()
    k = real.kinds()
    assert k["build"] == "reuse" and k["golden"] == "measure_golden"


def test_boot_seconds_no_action(real):
    real.ready()
    real.board["emulation"]["boot_seconds"] = 300
    real.board["memory_map"]["ddr"] = "0x80200000"
    real.write_board()
    assert _all_reuse(real.kinds())


def test_board_clusters_new_golden(real):
    real.ready()
    real.board["cpu"]["clusters"] = 1
    real.write_board()
    assert real.kinds()["golden"] == "measure_golden"


def test_missing_patch_refused(real):
    real.board["emulation"]["requires_qemu_patches"] = ["sdhci-v4-sdma", "uart-fifo"]
    real.write_board()
    plan = real.plan()
    assert plan.refused
    assert "uart-fifo" in plan.action("golden").verdict.sentence()


def test_simulator_reference_new_golden(repo, svc):
    repo.campaign(simulator="hfim-sim-qemu@9.2.3")
    _ready(repo, svc)
    repo.campaign(simulator="hfim-sim-qemu")
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_manifest_new_golden(real):
    real.ready()
    real.manifest["env"] = {"QEMU_AUDIO_DRV": "none"}
    real.write_manifest()
    assert real.kinds()["golden"] == "measure_golden"


def test_rebuilt_simulator_same_version(real):
    real.campaign(checkpoint={"anchor": "fim_init"})
    real.ready()
    keys_before = real.keys()
    old_checkpoint = (real.golden_root() / keys_before["golden"] / "checkpoints"
                      / keys_before["checkpoint"])
    real.image_id = "sha256:image-2"            # rebuilt, still 9.2.3
    k = real.kinds()
    assert k["build"] == "reuse" and k["golden"] == "measure_golden"
    with pytest.raises(CheckpointRefused):
        real.svc().verify_checkpoint(real.request(), old_checkpoint)


def test_rebuilt_simulator_publishes_a_new_key_and_keeps_the_old(real, monkeypatch):
    """The plan must not print "golden <new key> is stale" and then publish
    that key, which reads as a Golden rewritten in place. The Simulator
    Install is an Input of the Golden key: a rebuilt image gives a new key,
    the Stale Golden is the old key, and it is never touched."""
    from fim.cli import _prepare_campaign
    from fim.core.artifacts import ArtifactExists
    import fim.scripts.run_golden as rg
    from tests.artifacts.realrepo import fake_golden_run, tree_state
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    real.campaign(checkpoint={"anchor": "fim_init"})
    assert _prepare_campaign(str(real.path()), build=True, golden=True) == 0
    old = real.keys()
    old_dir = real.golden_root() / old["golden"]
    before = tree_state(old_dir)

    real.image_id = "sha256:image-2"            # hfim-sim-qemu rebuilt, still 9.2.3
    new = real.keys()
    assert new["golden"] != old["golden"] and new["checkpoint"] != old["checkpoint"]
    verdict = real.plan().action("golden").verdict
    assert verdict.status == "stale"
    assert verdict.key == new["golden"] and verdict.stale_key == old["golden"]
    text = verdict.sentence()
    assert text.startswith(f"golden {old['golden']} is stale, this campaign needs golden {new['golden']}")
    assert "image:" in text

    assert _prepare_campaign(str(real.path()), build=True, golden=True) == 0
    new_dir = real.golden_root() / new["golden"]
    assert (new_dir / "input-record.json").is_file()
    assert (new_dir / "checkpoints" / new["checkpoint"] / "snapshot.qcow2").is_file()
    assert tree_state(old_dir) == before         # the old Golden is untouched
    with pytest.raises(CheckpointRefused):       # and its Checkpoint refused
        real.svc().verify_checkpoint(real.request(), old_dir / "checkpoints" / old["checkpoint"])

    # Publishing an existing key never rewrites it, whatever the caller does.
    svc = real.svc()
    record = svc.record("golden", real.request())
    with pytest.raises(ArtifactExists):
        svc.store.publish_golden("app", record, lambda d: (d / "trace.json").write_text("x"))
    real.image_id = "sha256:image-1"
    record = real.svc().record("golden", real.request())
    assert record.key == old["golden"]           # host-independent: same Inputs, same key
    with pytest.raises(ArtifactExists):
        svc.store.publish_golden("app", record, lambda d: (d / "trace.json").write_text("x"))
    assert tree_state(old_dir) == before


def test_plugin_new_golden(real, monkeypatch):
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    real.ready()
    (real.package / "plugins" / "libicount.so").write_bytes(b"plugin 2")
    assert real.kinds()["golden"] == "measure_golden"


def test_docker_and_native_differ(real, monkeypatch):
    svc = real.svc()
    lc = svc.loader.load(real.path())
    docker = svc.simulator.fingerprint(lc)
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    native = real.svc().simulator.fingerprint(real.svc().loader.load(real.path()))
    assert docker.value.startswith("image:") and native.value.startswith("native:")
    assert docker.name == native.name and docker.value != native.value


def test_qemu_path_install_fingerprinted(real):
    qemu = real.tmp / "opt" / "qemu-system-riscv64"
    qemu.parent.mkdir(parents=True)
    qemu.write_text("#!/bin/sh\n# self-built qemu 1\n")
    real.board["emulation"]["requires_qemu_patches"] = []
    real.write_board()
    real.campaign(simulator=None, qemu_path=str(qemu))
    real.ready()
    assert real.kinds()["golden"] == "reuse"
    qemu.write_text("#!/bin/sh\n# self-built qemu 2\n")
    assert real.kinds()["golden"] == "measure_golden"


def test_included_value_new_golden(repo, svc):
    """What a correct run produces, shared by an included file:
    its value enters the Golden by group, and a comment changes nothing."""
    _ready(repo, svc)
    shared = repo.root / "campaigns" / "zephyr_pi" / "zephyr_pi.yaml"
    shared.write_text("# what zephyr_pi produces\n" + shared.read_text())
    assert kinds(svc, repo) == {"build": "reuse", "golden": "reuse"}
    repo.campaign(observable_outputs=["pi_digits", "crc"])
    assert kinds(svc, repo) == {"build": "reuse", "golden": "measure_golden"}


def test_injection_mode_new_golden(repo, svc):
    _ready(repo, svc)
    repo.campaign(injection_mode="icount")
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_env_new_golden(repo, svc):
    _ready(repo, svc)
    repo.env.values["HFIM_NO_ONE_INSN_PER_TB"] = "1"
    assert kinds(svc, repo) == {"build": "reuse", "golden": "measure_golden"}


def test_checkpoint_setting_new_checkpoint(repo, svc):
    _checkpointed(repo, svc)
    golden_before = keys(svc, repo)["golden"]
    repo.campaign(checkpoint={"anchor": "main"})
    k = kinds(svc, repo)
    assert k == {"build": "reuse", "golden": "reuse", "checkpoint": "take_checkpoint"}
    assert keys(svc, repo)["golden"] == golden_before


def test_feeder_new_golden(repo, svc):
    _ready(repo, svc)
    repo.campaign(serial_feeder_cmd="python3 feeder.py --rate 100")
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_gem5_shape_new_golden(repo, svc):
    _ready(repo, svc)
    repo.campaign(cache_config={"l1d_size": "64kB"})
    assert kinds(svc, repo)["golden"] == "measure_golden"


def test_window_follows_elf(repo, svc):
    _ready(repo, svc)
    golden = svc.record("golden", repo.request())
    assert not [f for f in golden.fingerprints if "window" in f.name]
    (repo.root / "build/zephyr_pi/zephyr.elf").write_bytes(b"ELF other window")
    assert svc.record("golden", repo.request()).key != golden.key


def test_cpu_map_follows_elf(repo, svc):
    _ready(repo, svc)
    golden = svc.record("golden", repo.request())
    assert not [f for f in golden.fingerprints if "cpu_hart" in f.name]
    (repo.root / "build/zephyr_pi/zephyr.elf").write_bytes(b"ELF other cpu map")
    assert svc.record("golden", repo.request()).key != golden.key


# -- Checkpoint and Result (C, R, S) -----------------------------------------

def test_checkpoint_refused_on_simulator_change(repo, svc):
    old = _checkpointed(repo, svc)
    svc.verify_checkpoint(repo.request(), old)          # matches today
    repo.sim_value = "image:sha256:qemu-build-2"
    with pytest.raises(CheckpointRefused):
        svc.verify_checkpoint(repo.request(), old)


def test_campaign_refuses_stale_golden(real):
    from fim.campaigns.base_campaign import CampaignSetupError
    from fim.campaigns.register_campaign import RegisterCampaign
    real.ready()
    real.campaign(num_cores=4)
    campaign = RegisterCampaign(str(real.path()))
    with pytest.raises(CampaignSetupError) as e:
        campaign._bind_golden()
    assert "num_cores" in str(e.value) and "hfim run" in str(e.value)


def test_faultlist_in_provenance(real):
    from fim.campaigns.golden_gate import bind_golden
    real.ready()
    faultlist = real.write("faultlists/f.csv", "injection_id,instruction_count\n1,100\n")
    real.campaign(faultlist_csv=str(faultlist))      # Injection Plan: same Golden
    config = dict(real.campaigns["c"])
    binding = bind_golden(str(real.path()), config, service=real.svc())
    prov = binding.provenance()
    assert prov["faultlist"]["source"] == str(faultlist)
    campaign = prov["records"]["campaign"]
    assert any(f["category"] == "faultlist" for f in campaign["fingerprints"])


def test_one_golden_layout(real, monkeypatch):
    """cli.py (the plan), run_golden.py (publish) and base_campaign.py (the
    gate) all name the same golden/<benchmark>/<key>/ directory."""
    import fim.scripts.run_golden as rg
    from fim.campaigns.golden_gate import bind_golden
    from tests.artifacts.realrepo import fake_golden_run
    real.build()
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    import sys
    monkeypatch.setattr(sys, "argv", ["run_golden", "app", "--config", str(real.path())])
    assert rg.main() == 0
    key = real.keys()["golden"]
    published = real.golden_root() / key
    assert (published / "input-record.json").is_file()
    assert real.plan().key("golden") == key
    config = dict(real.campaigns["c"])
    binding = bind_golden(str(real.path()), config, service=real.svc())
    assert Path(binding.golden_dir).resolve() == published.resolve()
