# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A board that HFIM does not ship, made by someone else in their own project.

A third party describes their board in board.yaml, keeps the simulator
options every campaign shares in one file under campaigns/ that the
campaigns include, and pins their own gem5 fork in hfim.yaml. Nothing in the
core names their board, CPU model, platform or fork. This file checks that
such a project runs through the ordinary mechanisms alone:

- the Resolver fills the shared Settings from the included file and the
  machine from the board, and records who chose each value;
- the golden and every injection launch the fork's platform scripts with
  the board's machine and the shared gem5_args, in order, on both the
  native and the Docker form of the fork;
- an included list is replaced whole, never merged, so a campaign that
  adds one option must state the whole list;
- the saved golden identity follows the shared file and the board, and the
  client snapshot carries both.

Every name here is invented. No gem5 runs: the command lines are recorded.
"""

import argparse
import itertools
import json
import logging
import os
import subprocess

import pytest
import yaml

from fim.core import gem5_controller
from fim.core.configuration.resolver import explain
from fim.core.gem5_launch import gem5_launch, machine_text
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.utils.config import load_config
from tests.hardware.fakes import write_elf

FORK = "hfim-sim-orchard"
VERSION = "4.2.0"
PIN = f"{FORK}@{VERSION}"
PLATFORM = "kestrel"
CPU = "WrenInOrderCPU"
IMAGE = f"{FORK}:{VERSION}"
IN_IMAGE = "/opt/orchard"

# The fork's manifest: a gem5 fork with a full-system platform of its own.
MANIFEST = {
    "name": FORK, "version": VERSION, "core": ">=1.1,<2",
    "description": "a gem5 fork with the Kestrel board",
    "backends": ["gem5"],
    "configs": {"golden": "configs/golden.py", "inject": "configs/inject.py",
                f"golden_{PLATFORM}": f"configs/golden_{PLATFORM}.py",
                f"inject_{PLATFORM}": f"configs/inject_{PLATFORM}.py"},
    "runtime": {
        "docker": {"image": IMAGE, "root": IN_IMAGE,
                   "binary": {"gem5": f"{IN_IMAGE}/build/RISCV/gem5.opt"}},
        "native": {"root": "${HFIM_SIM_ORCHARD}",
                   "binary": {"gem5": "${HFIM_SIM_ORCHARD}/build/RISCV/gem5.opt"}},
    },
}

# Only the properties HFIM reads for gem5, plus the board's name.
BOARD = {
    "board": {"name": "Kestrel KV-2"},
    "cpu": {"model": CPU, "cores": 1, "clock": "750MHz"},
    "cache": {"line_size": 32,
              "l1i": {"size": "16kB", "assoc": 2},
              "l1d": {"size": "16kB", "assoc": 4},
              "l2": {"enabled": False}},
    "memory": {"size": "128MB"},
}

# The shared fork options, and the shared file of a run that stops at fim_exit.
TIMING = ["--wren-bus-divider=3", "--wren-dram-clock=333MHz", "--wren-dram-ranks=1"]
SINGLE_RUN = "--stop-at-fim-exit"
SHARED = {"simulator_backend": "gem5", "gem5_platform": PLATFORM, "gem5_args": TIMING}
SHARED_SINGLE_RUN = {"include": "_kestrel.yaml", "gem5_args": TIMING + [SINGLE_RUN]}

# What the project owns: its benchmark, fault policy and run controls.
CAMPAIGN = {"include": "_kestrel_single_run.yaml", "benchmark": "app", "seed": 7,
            "num_injections": 2, "fault": "register", "target_registers": ["a0"],
            "fault_model": "single_bit_flip", "timeout": 60, "injection_mode": "timer",
            "elf_path": "benchmarks/app/build/app_riscv64.elf", "output_dir": "results"}

BOARD_MACHINE = [f"--cpu-type={CPU}", "--cpu-clock=750MHz", "--mem-size=128MB",
                 "--cacheline-size=32", "--l1i-size=16kB", "--l1i-assoc=2",
                 "--l1d-size=16kB", "--l1d-assoc=4", "--no-l2"]

_names = itertools.count()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A third-party project: its template pins the fork and names its board;
    the fork is installed both as a native root and as a Docker entry."""
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "FIM_GEM5_LD_PATH", "HFIM_RUNTIME",
                "HFIM_SIM_ORCHARD", "HFIM_SIM_GEM5"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    entry = home / "simulators" / FORK / VERSION
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(yaml.safe_dump(MANIFEST))

    native = tmp_path / "orchard-native"
    (native / "build" / "RISCV").mkdir(parents=True)
    (native / "build" / "RISCV" / "gem5.opt").write_text("#!/bin/sh\n")
    (native / "manifest.yaml").write_text(yaml.safe_dump(MANIFEST))

    root = tmp_path / "project"
    (root / "campaigns").mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "tools" / "build.sh").write_text("#!/bin/sh\nexit 0\n")
    (root / "hfim.yaml").write_text(yaml.safe_dump(
        {"template": "kestrel-project", "version": "0.1.0", "core": ">=1.18,<2",
         "simulator": PIN, "board": "board.yaml", "build": "tools/build.sh",
         "build_inputs": ["tools/build.sh"]}))
    (root / "board.yaml").write_text(yaml.safe_dump(BOARD))
    (root / "campaigns" / "_kestrel.yaml").write_text(yaml.safe_dump(SHARED))
    (root / "campaigns" / "_kestrel_single_run.yaml").write_text(
        yaml.safe_dump(SHARED_SINGLE_RUN))
    elf = root / CAMPAIGN["elf_path"]
    elf.parent.mkdir(parents=True)
    write_elf(str(elf))
    (root / "benchmarks" / "app" / "main.c").write_text("int main(void) { return 0; }\n")
    monkeypatch.chdir(root)
    return {"root": root, "native": native, "elf": elf}


def _campaign(project, **changes):
    """The campaign file, written under a name of its own, and its resolution."""
    path = project["root"] / "campaigns" / f"c{next(_names)}.yaml"
    body = {k: v for k, v in {**CAMPAIGN, **changes}.items() if v is not None}
    path.write_text(yaml.safe_dump(body))
    return path, load_config(str(path))


def _native(project, monkeypatch):
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    monkeypatch.setenv("HFIM_SIM_ORCHARD", str(project["native"]))


def _docker(monkeypatch):
    monkeypatch.setenv("HFIM_RUNTIME", "docker")


@pytest.fixture
def argv(monkeypatch):
    """Every gem5 command run, as a list of words. The fake leaves what the
    fork's platform scripts leave after a run that reached fim_exit."""
    seen = []

    def run(cmd, *args, **kwargs):
        words = [str(c) for c in cmd]
        seen.append(words)
        outdir = next(w.split("=", 1)[1] for w in words if w.startswith("--outdir="))
        os.makedirs(outdir, exist_ok=True)
        with open(os.path.join(outdir, "stats.txt"), "w") as f:
            f.write("simInsts 1000\n")
        with open(os.path.join(outdir, "simout"), "w") as f:
            f.write("")
        for word in words:
            if word.startswith("--state-dump="):
                with open(word.split("=", 1)[1], "w") as f:
                    json.dump({"fim_init_icount": 10, "fim_exit_icount": 900,
                               "fim_exit_a0": 0}, f)
        out = kwargs.get("stdout")
        if out is not None and hasattr(out, "write"):
            out.write(b"FIM_EXIT_CAUSE: fim_exit\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", run)
    return seen


def _golden_argv(project, argv, path):
    """The golden's command, through the golden script `hfim run` starts."""
    from fim.scripts.run_golden import _run_gem5_golden
    argv.clear()
    args = argparse.Namespace(benchmark="app", output_dir=str(project["root"] / "golden"),
                              gem5_binary=None, gem5_config=None, config_path=str(path),
                              timeout=None)
    assert _run_gem5_golden(args, str(project["elf"]), logging.getLogger("t")) == 0
    assert len(argv) == 1, argv
    return argv[0]


def _injection_argv(project, argv, config):
    """One injection's command, through the campaign's gem5 controller."""
    argv.clear()
    sim = Gem5SimulatorController()
    sim.setup({**config, "output_dir": str(project["root"] / "results" / "run")})
    sim.inject_register_fault("a0", 1, instruction_count=100)
    sim.continue_and_wait(timeout=5)
    assert len(argv) == 1, argv
    return argv[0]


def _launch(config):
    """The gem5 launch of a campaign, with the fork its pin resolves to."""
    from fim import __version__
    from fim.core.simulator_manifest import resolve_simulator
    return gem5_launch(config, resolve_simulator(config, __version__))


def _machine(words):
    keys = ("--cpu-type=", "--cpu-clock=", "--mem-size=", "--cacheline-size=", "--l1i-",
            "--l1d-", "--l2-", "--no-l2")
    return sorted(w for w in words if w.startswith(keys))


def _after_script(words, script):
    """The arguments after the config script, in order."""
    at = next(i for i, w in enumerate(words) if w.endswith(script))
    return words[at + 1:]


# -- the shared file and the board reach the fork's command line -----------------------

@pytest.mark.parametrize("form", ["native", "docker"])
def test_the_golden_and_every_injection_run_the_board_and_the_shared_options(
        project, argv, monkeypatch, form):
    _native(project, monkeypatch) if form == "native" else _docker(monkeypatch)
    path, config = _campaign(project)
    golden = _golden_argv(project, argv, path)
    injection = _injection_argv(project, argv, config)
    for words, script in ((golden, f"golden_{PLATFORM}.py"),
                          (injection, f"inject_{PLATFORM}.py")):
        assert _machine(words) == sorted(BOARD_MACHINE), words
        tail = _after_script(words, script)
        # The shared options keep their order, after the derived ones.
        assert [w for w in tail if w in TIMING + [SINGLE_RUN]] == TIMING + [SINGLE_RUN], tail
        if form == "native":
            assert words[0] == str(project["native"] / "build" / "RISCV" / "gem5.opt")
            assert words[2] == str(project["native"] / "configs" / script)
        else:
            assert words[:2] == ["docker", "run"] and IMAGE in words, words
            assert f"{IN_IMAGE}/build/RISCV/gem5.opt" in words
            assert f"{IN_IMAGE}/configs/{script}" in words


def test_the_core_passes_the_boards_cpu_name_through_unchanged(project):
    """The core keeps no list of CPU names: the fork's own model reaches it,
    and a cache target keeps it (only AtomicSimpleCPU gives way)."""
    _, config = _campaign(project, fault="cache_l1d", target_registers=None)
    assert config["cpu_model"] == CPU
    assert _launch(config).cpu_model == CPU


# -- who chose each value ------------------------------------------------------------

def test_each_value_names_its_origin(project):
    path, config = _campaign(project)
    origin = config.origins["gem5_args"]
    assert (origin.source, origin.where) == ("included file",
                                             "campaigns/_kestrel_single_run.yaml")
    assert origin.via == (f"campaigns/{path.name}",)
    platform = config.origins["gem5_platform"]
    assert (platform.source, platform.where) == ("included file", "campaigns/_kestrel.yaml")
    assert platform.via == (f"campaigns/{path.name}", "campaigns/_kestrel_single_run.yaml")
    assert config.origins["cpu_model"].derived_from == ("cpu.model",)
    assert config.origins["simulator"].source == "template manifest"

    lines = {line.split(" = ", 1)[0]: line for line in explain(config)}
    assert lines["gem5_args"] == (
        f"gem5_args = {json.dumps(TIMING + [SINGLE_RUN])}    [included file "
        f"campaigns/_kestrel_single_run.yaml (included by campaigns/{path.name})]")

    # The Run Fact the Provenance lists: each file once, its hash, its keys.
    files = {f["path"]: f for f in config["_included_files"]}
    assert set(files) == {"campaigns/_kestrel.yaml", "campaigns/_kestrel_single_run.yaml"}
    assert files["campaigns/_kestrel_single_run.yaml"]["keys"] == ["gem5_args"]
    assert files["campaigns/_kestrel.yaml"]["keys"] == ["gem5_platform", "simulator_backend"]
    from fim.core.artifacts.records import sha256_bytes
    for rel, f in files.items():
        assert f["sha256"] == sha256_bytes((project["root"] / rel).read_bytes()), rel


def test_the_start_line_names_the_fork_and_the_boards_machine(project, monkeypatch):
    from fim.cli import _what_runs
    _docker(monkeypatch)
    _, config = _campaign(project)
    lines = _what_runs(config)
    assert lines[0].startswith(f"simulator: {PIN} (docker), pinned by the template's")
    assert lines[1] == (f"machine: cpu {CPU} at 750MHz, L1I 16kB 2-way, L1D 16kB 4-way, "
                        "no L2, 32 B lines, 128MB memory (board.yaml)")
    assert machine_text(_launch(config), config) == lines[1][len("machine: "):]


def test_a_campaign_value_overrides_the_board_and_says_so(project, argv, monkeypatch):
    _docker(monkeypatch)
    _, config = _campaign(project, cpu_clock="500MHz")
    words = _injection_argv(project, argv, config)
    assert "--cpu-clock=500MHz" in words and f"--cpu-type={CPU}" in words, words
    assert config.origins["cpu_clock"].source == "campaign file"
    assert config.origins["cpu_model"].derived_from == ("cpu.model",)


# -- an included list is replaced whole --------------------------------------------------

def test_a_campaign_list_replaces_the_shared_list_whole(project, argv, monkeypatch):
    """Adding one option in the campaign drops every shared one: a list is
    filled whole, never merged. The record shows it: the shared file gave
    no gem5_args."""
    _docker(monkeypatch)
    _, config = _campaign(project, include="_kestrel.yaml", gem5_args=[SINGLE_RUN])
    assert list(config["gem5_args"]) == [SINGLE_RUN]
    assert config.origins["gem5_args"].source == "campaign file"
    files = {f["path"]: f["keys"] for f in config["_included_files"]}
    assert files == {"campaigns/_kestrel.yaml": ["gem5_platform", "simulator_backend"]}
    words = _injection_argv(project, argv, config)
    assert not set(TIMING) & set(words), words


def test_an_empty_list_is_a_value_and_null_is_not(project):
    """`gem5_args: []` states a list with nothing in it and wins; `null`
    leaves the setting unset, so the shared file fills it."""
    _, empty = _campaign(project, gem5_args=[])
    assert list(empty["gem5_args"]) == []
    assert empty.origins["gem5_args"].source == "campaign file"
    path = project["root"] / "campaigns" / f"c{next(_names)}.yaml"
    path.write_text(yaml.safe_dump(CAMPAIGN) + "gem5_args: null\n")
    unset = load_config(str(path))
    assert list(unset["gem5_args"]) == TIMING + [SINGLE_RUN]


def test_a_campaign_that_restates_the_whole_list_keeps_every_option(project, argv,
                                                                   monkeypatch):
    _docker(monkeypatch)
    _, config = _campaign(project, include="_kestrel.yaml",
                          gem5_args=TIMING + ["--wren-trace=off", SINGLE_RUN])
    words = _injection_argv(project, argv, config)
    tail = _after_script(words, f"inject_{PLATFORM}.py")
    assert [w for w in tail if w.startswith("--wren-") or w == SINGLE_RUN] == \
        TIMING + ["--wren-trace=off", SINGLE_RUN], tail


def test_the_first_include_listed_wins_whole(project):
    _, config = _campaign(project, include=["_kestrel_single_run.yaml", "_kestrel.yaml"])
    assert list(config["gem5_args"]) == TIMING + [SINGLE_RUN]
    _, config = _campaign(project, include=["_kestrel.yaml", "_kestrel_single_run.yaml"])
    assert list(config["gem5_args"]) == TIMING


# -- the saved golden identity and the client snapshot ------------------------------------

@pytest.fixture
def service(project, monkeypatch):
    """The golden identity of a campaign file, through the adapters every
    hfim caller uses."""
    import fim.core.artifacts.adapters.simulator as sim
    from fim.core.artifacts import PlanRequest
    from fim.core.artifacts.adapters import service_for
    _docker(monkeypatch)
    monkeypatch.setattr(sim, "docker_image_id", lambda image: "sha256:orchard-1")

    def golden_key(path):
        return service_for(path, persist_cache=False).record("golden", PlanRequest(path)).key
    return golden_key


def test_the_golden_identity_follows_the_shared_file_and_the_board(project, service):
    root = project["root"]
    path, _ = _campaign(project)
    first = service(path)
    assert service(path) == first

    # A name is a description: the same golden.
    (root / "board.yaml").write_text(yaml.safe_dump(
        {**BOARD, "board": {"name": "Kestrel KV-2, second batch"}}))
    assert service(path) == first

    # The CPU model is the machine: another golden.
    (root / "board.yaml").write_text(yaml.safe_dump(
        {**BOARD, "cpu": {**BOARD["cpu"], "model": "WrenOutOfOrderCPU"}}))
    other_cpu = service(path)
    assert other_cpu != first
    (root / "board.yaml").write_text(yaml.safe_dump(BOARD))
    assert service(path) == first

    # An edit to the shared file reaches every campaign that includes it.
    shared = root / "campaigns" / "_kestrel_single_run.yaml"
    shared.write_text(yaml.safe_dump(
        {**SHARED_SINGLE_RUN, "gem5_args": ["--wren-bus-divider=4"] + TIMING[1:] + [SINGLE_RUN]}))
    assert service(path) not in (first, other_cpu)


def test_the_snapshot_carries_the_board_and_every_shared_file(project, monkeypatch):
    from fim.remote.snapshot import SnapshotBuilder, default_input_files
    _docker(monkeypatch)
    root = project["root"]
    path, _ = _campaign(project)
    rel = {p.resolve().relative_to(root.resolve()).as_posix()
           for p in map(lambda f: f if f.is_absolute() else root / f, default_input_files(path))}
    assert {"hfim.yaml", "board.yaml", "campaigns/_kestrel.yaml",
            "campaigns/_kestrel_single_run.yaml", f"campaigns/{path.name}"} <= rel, rel

    snapshot = SnapshotBuilder(root, git=lambda r: {"git_commit": "none", "dirty": False}
                               ).build([path])
    assert {"board.yaml", "campaigns/_kestrel.yaml",
            "campaigns/_kestrel_single_run.yaml"} <= set(snapshot.manifest.paths())
    assert not [p for p in snapshot.manifest.paths() if p.startswith(("golden/", "results/"))]
