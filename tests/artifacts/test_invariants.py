# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The artifact invariants that need no adapter, plus the coverage rows for
a raised measurement version and the Injection Plan keys."""
import hashlib
import json
import re
from pathlib import Path

import pytest

from fim.core.artifacts import MEASUREMENT_VERSION, CheckpointRefused, GoldenRefused
from fim.core.artifacts.classification import Group, keys_in
from tests.artifacts.conftest import Repo, make_service, keys

REPO_ROOT = Path(__file__).resolve().parents[2]
GUARD = Path(__file__).with_name("measurement_guard.json")
ALLOWLIST = Path(__file__).with_name("fingerprint_allowlist.txt")

# Settings whose change must leave the Build and Golden alone: a
# sample value per Injection Plan key the fixture does not set already.
INJECTION_PLAN_VALUES = {
    "seed": 99, "num_injections": 7, "fault": "memory", "timeout": 120,
    "injection_timeout": 45, "target_core": [1, 2], "target_cluster": 1,
    "memory_per_core": True, "fault_model": "stuck_at_1", "bit_width": 8,
    "crash_patterns": ["panic"], "hang_icount_factor": 3, "max_instructions": 10**9,
    "warmup_instructions": 1000, "allow_zero_register": True,
}


def _built(repo, svc, name="c"):
    repo.build(svc, name)
    return svc


# -- Parent Records ----------------------------------------------------------

def test_golden_names_its_build_as_parent(repo, svc):
    _built(repo, svc)
    req = repo.request()
    assert svc.record("golden", req).parent_key == svc.record("build", req).key


def test_checkpoint_names_its_golden_and_the_simulator(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _built(repo, svc)
    req = repo.request()
    ck = svc.record("checkpoint", req)
    assert ck.parent_key == svc.record("golden", req).key
    assert ck.value_of("simulator", "hfim-sim-qemu@9.2.3") == repo.sim_value


# -- Propagation -------------------------------------------------------------

def test_a_program_input_changes_the_build_key(repo, svc):
    _built(repo, svc)
    first = keys(svc, repo)["build"]
    repo.write("benchmarks/common/fim_zephyr.c", "void fim_exit(int c) { for (;;); }\n")
    second = keys(svc, repo)["build"]
    assert second != first
    repo.campaign(build_optflag="-O3")
    assert keys(svc, repo)["build"] not in (first, second)
    repo.env.values["OPTFLAG"] = "-O0"
    assert len({first, second, keys(svc, repo)["build"]}) == 3


@pytest.mark.parametrize("key, value", [
    ("num_cores", 4), ("qemu_machine", "sifive_u"), ("qemu_memory", "2G"),
    ("qemu_args", ["-d", "int"]), ("injection_mode", "icount"), ("firmware_entry", "0x20220000"),
])
def test_an_execution_setup_input_changes_only_the_golden(repo, svc, key, value):
    _built(repo, svc)
    before = keys(svc, repo)
    repo.campaign(**{key: value})
    after = keys(svc, repo)
    assert after["build"] == before["build"]
    assert after["golden"] != before["golden"]


def test_an_injection_plan_setting_changes_neither(repo, svc):
    _built(repo, svc)
    before = keys(svc, repo)
    repo.campaign(seed=7, num_injections=5000, timeout=999, fault="memory")
    assert keys(svc, repo) == before


def test_a_neutral_setting_or_board_property_changes_nothing(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _built(repo, svc)
    before = keys(svc, repo)
    repo.campaign(num_workers=32, output_dir="elsewhere", log_level="DEBUG",
                  results_store="ssh://lab/archive", description="x")
    repo.board["emulation.boot_seconds"] = 300
    repo.board["memory_map.ddr"] = "0x80000000"
    assert keys(svc, repo) == before


# -- Measurement Version -----------------------------------------------------

def test_raising_the_measurement_version_changes_every_golden_key(repo, svc):
    _built(repo, svc)
    later = make_service(repo, measurement_version=MEASUREMENT_VERSION + 1)
    req = repo.request()
    assert later.record("golden", req).key != svc.record("golden", req).key
    assert later.record("build", req).key == svc.record("build", req).key


def test_gem5_observable_version_invalidates_only_gem5_output_captures(repo, svc, monkeypatch):
    from fim.core.artifacts import staleness
    _built(repo, svc)
    obs = {"variables": [{"name": "result"}]}
    repo.campaign("observed", simulator_backend="gem5", observable_outputs=obs)
    repo.campaign("uart", simulator_backend="gem5", observable_outputs=None)
    repo.campaign("other", simulator_backend="qemu", observable_outputs=obs)

    def records(name):
        return {kind: svc.record(kind, repo.request(name)).key
                for kind in ("build", "golden", "campaign")}

    before = {name: records(name) for name in ("observed", "uart", "other")}
    monkeypatch.setattr(staleness, "GEM5_OBSERVABLE_VERSION",
                        staleness.GEM5_OBSERVABLE_VERSION + 1)
    after = records("observed")
    assert before["observed"]["build"] == after["build"]
    for kind in ("golden", "campaign"):
        assert before["observed"][kind] != after[kind]
    for name in ("uart", "other"):
        assert before[name] == records(name)


def test_a_core_release_without_a_raise_keeps_golden_keys(repo, svc):
    _built(repo, svc)
    newer = make_service(repo, core_version="1.11.13")
    req = repo.request()
    a, b = svc.record("golden", req), newer.record("golden", req)
    assert a.key == b.key and a.created_by != b.created_by


# Measuring code that lives in a module too large to pin whole: the gem5
# controller's reading of a run's guest output, which a gem5 Golden records
# (expected_output.txt and expected_output_streams.json).
MEASUREMENT_FUNCTIONS = (
    "fim.core.gem5_controller:GEM5Controller.guest_output",
    "fim.core.gem5_controller:GEM5Controller.get_uart_output",
    "fim.core.gem5_controller:_decode",
)


def _function_digest(name):
    import importlib
    import inspect
    module, _, qual = name.partition(":")
    obj = importlib.import_module(module)
    for part in qual.split("."):
        obj = getattr(obj, part)
    return "sha256:" + hashlib.sha256(inspect.getsource(obj).encode()).hexdigest()


def _measurement_digests():
    guard = json.loads(GUARD.read_text())
    now = {rel: "sha256:" + hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()
           for rel in guard["files"] if rel not in MEASUREMENT_FUNCTIONS}
    now.update({name: _function_digest(name) for name in MEASUREMENT_FUNCTIONS})
    return guard, now


def test_measurement_code_changes_need_a_measurement_version_decision():
    """The code that decides what a Golden records is pinned with the
    Measurement Version it was released under. Changing it fails here until
    someone decides: raise MEASUREMENT_VERSION (the Golden output changes),
    or re-pin (it does not): `python -m tests.artifacts.test_invariants`."""
    guard, now = _measurement_digests()
    from fim.core.artifacts.records import GEM5_OBSERVABLE_VERSION
    assert guard["gem5_observable_version"] == GEM5_OBSERVABLE_VERSION, \
        "gem5 output version changed, re-pin the guard"
    changed = sorted(rel for rel, d in now.items() if guard["files"].get(rel) != d)
    assert guard["measurement_version"] == MEASUREMENT_VERSION or not changed, \
        "MEASUREMENT_VERSION was raised: re-pin the guard"
    assert not changed, (
        f"measurement code changed: {changed}. If the Golden output changes, raise "
        f"MEASUREMENT_VERSION in fim/core/artifacts/records.py; then, either way, "
        f"re-pin with: python -m tests.artifacts.test_invariants")


def _ovp_measurement_digest():
    """The code that decides what an OVP Golden records: run_golden and the
    golden checks of the OVP controller (fim/core/ovp_simulator.py)."""
    import inspect
    from fim.core.ovp_simulator import OVPSimulatorController as C
    from fim.core.gem5_observable import resolve_observable_vars
    from fim.core.golden_view import memory_regions
    src = "".join(inspect.getsource(f) for f in (
        C.run_golden, C._golden_problem, resolve_observable_vars, memory_regions))
    return "sha256:" + hashlib.sha256(src.encode()).hexdigest()


def test_inv15_ovp_measurement_code_changes_need_an_ovp_measurement_version_decision():
    """inv15 for the OVP Golden, whose version is records.OVP_MEASUREMENT_VERSION
    (it enters the OVP simulator fingerprint only). Changing the measuring
    code fails here until someone raises it or re-pins:
    `python -m tests.artifacts.test_invariants`."""
    from fim.core.artifacts.records import OVP_MEASUREMENT_VERSION
    ovp = json.loads(GUARD.read_text())["ovp"]
    assert ovp["measurement_version"] == OVP_MEASUREMENT_VERSION \
        or ovp["digest"] == _ovp_measurement_digest(), \
        "OVP_MEASUREMENT_VERSION was raised: re-pin the guard"
    assert ovp["digest"] == _ovp_measurement_digest(), (
        "OVP Golden measurement code changed (OVPSimulatorController.run_golden/"
        "_golden_problem). If the Golden output changes, raise OVP_MEASUREMENT_VERSION "
        "in fim/core/artifacts/records.py; then, either way, re-pin with: "
        "python -m tests.artifacts.test_invariants")


def _rtl_measurement_digest():
    """The code that decides what an RTL Golden records and what an RTL
    campaign draws: run_golden, and the seeded draw over the targets left
    after pruning (fim/core/rtl_simulator.py, fim/core/rtl_plan.py)."""
    import inspect
    from fim.core import rtl_plan
    from fim.core.rtl_simulator import RTLSimulatorController as C
    src = "".join(inspect.getsource(f) for f in (
        C.run_golden, C.draw_faultlist, C._draw_memory, C._draw_cache, C._stack_envelope,
        C._check_dcache, C._cores_trace, C._cpu_harts,
        rtl_plan.parse_targets, rtl_plan.select, rtl_plan.select_registers,
        rtl_plan.select_cache, rtl_plan.prune, rtl_plan.draw, rtl_plan.draw_memory,
        rtl_plan.unread_accesses, rtl_plan.cache_lines, rtl_plan.draw_valid_lines,
        rtl_plan._spans, rtl_plan.check_problem, rtl_plan.dcache_unread,
        rtl_plan.pending_problem, rtl_plan.arrivals_of))
    return "sha256:" + hashlib.sha256(src.encode()).hexdigest()


def test_inv15_rtl_measurement_code_changes_need_an_rtl_measurement_version_decision():
    """inv15 for the RTL backend, whose version is records.RTL_MEASUREMENT_VERSION
    (it enters the RTL simulator fingerprint only). Changing the measuring
    code fails here until someone raises it or re-pins:
    `python -m tests.artifacts.test_invariants`."""
    from fim.core.artifacts.records import RTL_MEASUREMENT_VERSION
    rtl = json.loads(GUARD.read_text())["rtl"]
    assert rtl["measurement_version"] == RTL_MEASUREMENT_VERSION \
        or rtl["digest"] == _rtl_measurement_digest(), \
        "RTL_MEASUREMENT_VERSION was raised: re-pin the guard"
    assert rtl["digest"] == _rtl_measurement_digest(), (
        "RTL measurement code changed (RTLSimulatorController.run_golden/draw_faultlist, "
        "rtl_plan's draw). If the Golden or the draw changes, raise RTL_MEASUREMENT_VERSION "
        "in fim/core/artifacts/records.py; then, either way, re-pin with: "
        "python -m tests.artifacts.test_invariants")


# -- Simulator, Firmware, Boot Image, Checkpoint -----------------------------

def test_a_rebuilt_simulator_changes_golden_and_checkpoint(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _built(repo, svc)
    before = keys(svc, repo)
    repo.sim_value = "image:sha256:qemu-build-2"     # same package version, new build
    after = keys(svc, repo)
    assert after["build"] == before["build"]
    assert after["golden"] != before["golden"]
    assert after["checkpoint"] != before["checkpoint"]


@pytest.mark.parametrize("rel", ["build/zephyr_pi/hss.elf", "build/zephyr_pi/sd.img"])
def test_firmware_or_boot_image_change_the_golden(repo, svc, rel):
    _built(repo, svc)
    before = keys(svc, repo)
    (repo.root / rel).write_bytes(b"patched")
    after = keys(svc, repo)
    assert after["golden"] != before["golden"] and after["build"] == before["build"]


def test_a_checkpoint_setting_changes_only_the_checkpoint(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _built(repo, svc)
    before = keys(svc, repo)
    repo.campaign(checkpoint={"anchor": "main"})
    after = keys(svc, repo)
    assert after["golden"] == before["golden"]
    assert after["checkpoint"] != before["checkpoint"]


def test_a_checkpoint_restores_only_into_its_golden(repo, svc):
    repo.campaign(checkpoint={"anchor": "fim_init"})
    _built(repo, svc)
    gdir = repo.measure(svc)
    ck = svc.record("checkpoint", repo.request())
    cdir = svc.store.publish_checkpoint("zephyr_pi", gdir.name, ck, lambda d: None)
    assert svc.verify_checkpoint(repo.request(), cdir) == ck
    repo.campaign("four", num_cores=4)                  # same ELF, other Execution Setup
    with pytest.raises(CheckpointRefused, match="belongs to Golden"):
        svc.verify_checkpoint(repo.request("four"), cdir)
    old_seal = cdir.parent / "sealed-by-1.11"
    old_seal.mkdir()
    (old_seal / "SEAL").write_text("elf_sha256=...\nanchor=0x80000000\n")
    with pytest.raises(CheckpointRefused, match="older core"):
        svc.verify_checkpoint(repo.request(), old_seal)


# -- Sharing and isolation ---------------------------------------------------

def test_no_run_deletes_or_rewrites_a_golden(real, monkeypatch):
    """A published Golden is never rewritten or
    deleted by a run. Runs through `hfim run`'s preparation with the golden
    run faked: a new Execution Setup, a source edit and a rerun of the same
    campaign each leave every published Golden, and a legacy one, byte for
    byte as they were. Only `hfim golden prune` removes one, on request
    (tests/artifacts/test_retention.py); the store offers no removal."""
    import fim.scripts.run_golden as rg
    from fim.cli import _prepare_campaign
    from fim.core.artifacts import ArtifactExists, LocalArtifactStore
    from tests.artifacts.realrepo import fake_golden_run, tree_state
    fake_golden_run.calls = []
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    prepare = lambda: _prepare_campaign(str(real.path()), build=True, golden=True)

    assert prepare() == 0
    (real.golden_root() / "trace.json").write_text("{}")       # a flat legacy Golden
    before = tree_state(real.root / "golden")
    svc = real.svc()
    rec = svc.record("golden", real.request())
    with pytest.raises(ArtifactExists):
        svc.store.publish_golden("app", rec, lambda d: (d / "trace.json").write_text("NEW"))

    real.campaign(num_cores=4)                                  # Execution Setup
    assert prepare() == 0
    real.write("benchmarks/app/src/main.c", "int main(void) { return 7; }\n")   # Program
    assert prepare() == 0
    real.campaign(num_cores=5)                                  # back to the first
    assert prepare() == 0
    after = tree_state(real.root / "golden")
    assert {k: after.get(k) for k in before} == before
    assert len(after) > len(before)                             # new Goldens beside them

    public = [m for m in dir(LocalArtifactStore) if not m.startswith("_")]
    assert not [m for m in public if any(w in m for w in ("delete", "remove", "prune", "clear"))]


def test_one_execution_setup_shares_one_golden(repo, svc):
    _built(repo, svc)
    gdir = repo.measure(svc)
    repo.campaign("memory_faults", fault="memory", seed=5, num_injections=10)
    plan = svc.plan(repo.request("memory_faults"))
    assert plan.kinds() == [("build", "reuse"), ("golden", "reuse")]
    assert svc.golden_dir(repo.request("memory_faults")) == gdir


def test_two_execution_setups_never_share_or_overwrite(repo, svc):
    _built(repo, svc)
    five = repo.measure(svc)
    repo.campaign("four", num_cores=4)
    plan = svc.plan(repo.request("four"))
    assert plan.action("golden").kind == "measure_golden"
    assert "num_cores was 5, now 4" in plan.action("golden").verdict.sentence()
    four = repo.measure(svc, "four")
    assert four != five and five.is_dir() and four.is_dir()
    assert svc.verify_golden(repo.request()) == five
    assert svc.verify_golden(repo.request("four")) == four


# -- Location independence ---------------------------------------------------

def test_record_keys_do_not_depend_on_root_path_or_user(tmp_path):
    def native_repo(root, tools):
        repo = Repo(root)
        (tools / "zephyr").mkdir(parents=True)
        (tools / "zephyr" / "COMMIT").write_text("d1978d9a+dirty\n")
        (tools / "bin").mkdir()
        (tools / "bin" / "riscv-none-elf-gcc").write_bytes(b"gcc 12.1.0")
        repo.toolchain_block = {"image": "tools/Dockerfile.build", "native_when": "ZEPHYR_BASE",
                                "native": {"binaries": ["${XPACK_CC_DIR}/riscv-none-elf-gcc"],
                                           "git": ["${ZEPHYR_BASE}"],
                                           "commands": ["${ZEPHYR_PYTHON} -m west --version"]}}
        repo.env.values = {"ZEPHYR_BASE": str(tools / "zephyr"),
                           "XPACK_CC_DIR": str(tools / "bin"), "ZEPHYR_PYTHON": "/usr/bin/python3"}
        return repo

    a = native_repo(tmp_path / "home" / "alice" / "campaigns", tmp_path / "opt" / "toolchains")
    b = native_repo(tmp_path / "srv" / "fim" / "users" / "bob" / "repo", tmp_path / "home" / "bob" / "sdk")
    sa, sb = make_service(a), make_service(b)
    for repo, svc in ((a, sa), (b, sb)):
        repo.build(svc)
    assert keys(sa, a) == keys(sb, b)
    assert sa.record("build", a.request()).value_of("toolchain", "build_mode") == "native"
    text = sa.record("golden", a.request()).to_json().decode()
    assert str(tmp_path) not in text and str(tmp_path) not in sa.record("build", a.request()).to_json().decode()


def test_a_legacy_golden_is_never_chosen(repo, svc):
    _built(repo, svc)
    flat = repo.root / "golden" / "zephyr_pi"
    flat.mkdir(parents=True)
    (flat / "trace.json").write_text('{"measured_from": {"elf_sha256": "old"}}')
    plan = svc.plan(repo.request())
    golden = plan.action("golden")
    assert golden.kind == "measure_golden" and golden.verdict.status == "legacy"
    with pytest.raises(GoldenRefused):
        svc.verify_golden(repo.request())
    # Even --no-golden --allow-stale never runs against a Legacy Golden.
    plan = svc.plan(repo.request(allow_golden=False, allow_stale=True))
    assert plan.action("golden").kind == "refuse"
    assert (flat / "trace.json").exists(), "legacy files stay in place"
    keyed = repo.measure(svc)
    assert svc.verify_golden(repo.request()) == keyed
    assert flat in svc.store.legacy_goldens("zephyr_pi")


def _fingerprint_lines():
    allowed = {}
    for line in ALLOWLIST.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            path, _, pattern = line.partition(":")
            allowed.setdefault(path.strip(), []).append(pattern.strip())
    offenders = []
    for py in sorted((REPO_ROOT / "fim").rglob("*.py")):
        rel = py.relative_to(REPO_ROOT).as_posix()
        if rel.startswith("fim/core/artifacts/"):
            continue
        for n, text in enumerate(py.read_text().splitlines(), 1):
            if re.search(r"hashlib|sha256\(", text):
                if not any(p and p in text for p in allowed.get(rel, [])):
                    offenders.append(f"{rel}:{n}: {text.strip()}")
    return offenders


def test_no_fingerprint_code_outside_the_module():
    assert _fingerprint_lines() == [], (
        "an Input Fingerprint is computed outside fim/core/artifacts/; call the "
        "Staleness service instead")


def test_neutral_provenance_entries_enter_no_key(repo, svc):
    _built(repo, svc)
    plain = svc.record("campaign", repo.request())
    tagged = svc.record("campaign", repo.request(neutral={
        "machine": "lab1", "submission_id": "s-42", "snapshot_identity": "sha256:x",
        "core_identity": "1.11.12", "transport": "ssh-tunnel"}))
    assert tagged.key == plain.key
    assert tagged.neutral["transport"] == "ssh-tunnel"
    assert tagged.neutral["num_workers"] == 4          # Neutral settings are recorded too
    with pytest.raises(ValueError):
        svc.record("campaign", repo.request(neutral={"seed": 1}))


def test_input_files_are_exactly_the_fingerprinted_files(repo, svc):
    faultlist = repo.write("results/old/faultlist.csv", "id,pc\n1,0x80000000\n")
    repo.campaign(faultlist_csv="results/old/faultlist.csv")
    _built(repo, svc)
    files = set(svc.input_files(repo.request()))
    r = repo.root
    shared = r / "campaigns/zephyr_pi/zephyr_pi.yaml"
    expected = {r / "benchmarks/zephyr_pi/src/main.c", shared,
                r / "benchmarks/common/fim_zephyr.c", r / "campaigns/c.yaml",
                r / "hfim.yaml", r / "board.yaml", faultlist}
    assert files == expected
    assert not [f for f in files if "build" in f.relative_to(r).parts]
    before = keys(svc, repo)
    for f in files - {r / "campaigns/c.yaml", shared, r / "hfim.yaml", r / "board.yaml"}:
        f.write_text(f.read_text() + "\n// changed\n")
    after = keys(svc, repo)
    assert after["build"] != before["build"]
    assert svc.record("campaign", repo.request()).value_of("faultlist", "faultlist_csv") \
        != "absent"


# -- Coverage rows -----------------------------------------------------------

def test_measurement_version_new_golden(repo, svc):
    _built(repo, svc)
    repo.measure(svc)
    repo.campaign("four", num_cores=4)
    repo.measure(svc, "four")
    later = make_service(repo, measurement_version=MEASUREMENT_VERSION + 1)
    for name in ("c", "four"):
        plan = later.plan(repo.request(name))
        assert plan.action("build").kind == "reuse"
        assert plan.action("golden").kind == "measure_golden"
        assert (f"measurement_version was {MEASUREMENT_VERSION}, now {MEASUREMENT_VERSION + 1}"
                in plan.action("golden").verdict.sentence())


def test_a_golden_measured_before_the_guest_streams_is_measured_again(repo):
    """A Golden published under measurement version 4 (hfim 1.18.3 and
    before) records a gem5 run's guest output as text only, where this core
    records the bytes of each stream: upgrading the core takes a fresh
    measurement and never reuses it."""
    old = make_service(repo, measurement_version=4)
    _built(repo, old)
    repo.measure(old)
    assert old.plan(repo.request()).action("golden").kind == "reuse"
    plan = make_service(repo).plan(repo.request())
    assert plan.action("build").kind == "reuse"
    assert plan.action("golden").kind == "measure_golden"
    assert f"measurement_version was 4, now {MEASUREMENT_VERSION}" \
        in plan.action("golden").verdict.sentence()


@pytest.mark.parametrize("key", sorted(INJECTION_PLAN_VALUES))
def test_injection_plan_keys_no_golden(repo, svc, key):
    assert key in keys_in(Group.INJECTION_PLAN)
    _built(repo, svc)
    gdir = repo.measure(svc)
    golden_before = svc.record("golden", repo.request())
    campaign_before = svc.record("campaign", repo.request()).key
    repo.campaign(**{key: INJECTION_PLAN_VALUES[key]})
    assert svc.record("golden", repo.request()) == golden_before
    assert svc.verify_golden(repo.request()) == gdir
    assert svc.record("campaign", repo.request()).key != campaign_before


def _pin():
    guard = json.loads(GUARD.read_text())
    from fim.core.artifacts.records import GEM5_OBSERVABLE_VERSION
    guard["gem5_observable_version"] = GEM5_OBSERVABLE_VERSION
    guard["measurement_version"] = MEASUREMENT_VERSION
    _, guard["files"] = _measurement_digests()
    from fim.core.artifacts.records import OVP_MEASUREMENT_VERSION
    guard["ovp"] = {"digest": _ovp_measurement_digest(),
                    "measurement_version": OVP_MEASUREMENT_VERSION}
    from fim.core.artifacts.records import RTL_MEASUREMENT_VERSION
    guard["rtl"] = {"digest": _rtl_measurement_digest(),
                    "measurement_version": RTL_MEASUREMENT_VERSION}
    GUARD.write_text(json.dumps(guard, indent=2, sort_keys=True) + "\n")
    print(f"pinned {len(guard['files'])} measurement files at MEASUREMENT_VERSION={MEASUREMENT_VERSION}"
          f", the OVP Golden at OVP_MEASUREMENT_VERSION={OVP_MEASUREMENT_VERSION}"
          f" and RTL at RTL_MEASUREMENT_VERSION={RTL_MEASUREMENT_VERSION}")


if __name__ == "__main__":
    _pin()
