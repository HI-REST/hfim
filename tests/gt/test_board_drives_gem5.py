# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The board drives gem5.

The board drives gem5 as it drives QEMU: its CPU model, clock, line size,
each cache level's size and associativity, whether there is an L2, and its
memory size reach the gem5 command of the Golden and of every injection, in
the order campaign, board, package default, each with its Origin, in the
start line and in the Provenance. So the C906 board's MinorCPU, 32 kB 4-way
L1s and no L2 are what gem5 runs, and cache_set and cache_way are checked
against the cache gem5 runs. The board's emulation: section is QEMU's and reaches no gem5
command. No gem5 runs here: its command line is recorded.
"""

import argparse
import itertools
import logging
import subprocess

import pytest
import yaml

from fim.core import CampaignSetupError, create_simulator_controller, gem5_controller
from fim.core.gem5_launch import gem5_launch, machine_origin, machine_text
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.utils.config import load_config

PACKAGE = "hfim-sim-gem5@23.0.3"
MANIFEST = {
    "name": "hfim-sim-gem5", "version": "23.0.3", "core": ">=1.1,<2",
    "description": "gem5 23.0 and HFIM's fault injectors",
    "backends": ["gem5", "gem5-ruby"],
    "sdk": {"build_target": "gem5-se", "toolchains": {"riscv64": "riscv64-linux-gnu-gcc"}},
    "configs": {"golden": "integration/configs/fim_golden.py",
                "inject": "integration/configs/fim_inject.py",
                "inject_ruby": "integration/configs/fim_inject_ruby.py"},
    "runtime": {"docker": {
        "image": "hfim-sim-gem5:23.0.3", "root": "/opt/hfim-sim-gem5",
        "binary": {"gem5": "/opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt",
                   "gem5-ruby": "/opt/hfim-sim-gem5/gem5/build/RISCV_MESI_Two_Level/gem5.opt"}}},
}

# The C906 as gem5 models it, with a QEMU section that must not reach gem5.
C906 = {
    "board": {"name": "XuanTie C906 (Nezha D1)"},
    "cpu": {"model": "MinorCPU", "clock": "1GHz", "cores": 1,
            "harts": [{"hart": 0, "cluster": 0}, {"hart": 1, "cluster": 0}]},
    "cache": {"line_size": 64,
              "l1i": {"size": "32kB", "assoc": 4},
              "l1d": {"size": "32kB", "assoc": 4},
              "l2": {"enabled": False}},
    "memory": {"size": "512MB"},
    "emulation": {"qemu_machine": "microchip-icicle-kit", "qemu_cpu": "c906fdv",
                  "qemu_memory": "2G"},
}

CAMPAIGN = {"benchmark": "fibonacci", "seed": 1, "num_injections": 2, "fault": "register",
            "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": 60,
            "simulator_backend": "gem5"}

_names = itertools.count()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A campaign repository whose template pins the gem5 package and names
    the C906 board, with that package registered under HFIM_HOME."""
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "FIM_GEM5_LD_PATH", "HFIM_RUNTIME",
                "HFIM_SIM_GEM5"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    entry = home / "simulators" / "hfim-sim-gem5" / "23.0.3"
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(yaml.safe_dump(MANIFEST))
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text(yaml.safe_dump(
        {"template": "hfim-template-nezha-c906-gem5", "board": "board.yaml",
         "simulator": PACKAGE}))
    monkeypatch.chdir(root)
    return root


def _board(root, board):
    (root / "board.yaml").write_text(yaml.safe_dump(board))


def _resolve(root, board=C906, **changes):
    """The campaign resolved as `hfim run` resolves it, each in a file of
    its own. Boards are read once per path, so a test writes one board."""
    _board(root, board)
    path = root / "campaigns" / f"c{next(_names)}.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in {**CAMPAIGN, **changes}.items()
                                    if v is not None}))
    return path, load_config(str(path))


@pytest.fixture
def argv(monkeypatch):
    """Every gem5 command line run, as a list of words; no gem5 runs."""
    seen = []

    def record(cmd, *a, **k):
        seen.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", record)
    return seen


def _golden_argv(tmp_path, argv, path):
    """The Golden's command, through the golden script `hfim run` starts."""
    from fim.scripts.run_golden import _run_gem5_golden
    argv.clear()
    args = argparse.Namespace(benchmark="fibonacci", output_dir=str(tmp_path / "golden"),
                              gem5_binary=None, gem5_config=None, config_path=str(path),
                              timeout=None)
    assert _run_gem5_golden(args, str(tmp_path / "fibonacci_riscv64_gem5.elf"),
                            logging.getLogger("t")) == 0
    assert len(argv) == 1, argv
    return argv[0]


def _injection_argv(tmp_path, argv, config, target="register"):
    """One injection's command, through the campaign's gem5 controller."""
    argv.clear()
    sim = Gem5SimulatorController()
    sim.setup({**config, "output_dir": str(tmp_path / "out")})
    if target == "register":
        sim.inject_register_fault("a0", 1, instruction_count=10)
    else:
        sim.inject_ultra_fault(target, {"fault_mask": 1, "instruction_count": 10})
    sim.continue_and_wait(timeout=5)
    assert len(argv) == 1, argv
    return argv[0]


def _machine_args(words):
    """The options that say what machine gem5 builds."""
    keys = ("--cpu-type=", "--cpu-clock=", "--mem-size=", "--cacheline-size=", "--l1i-",
            "--l1d-", "--l2-", "--no-l2", "--num-cpus=")
    return [w for w in words if w.startswith(keys)]


BOARD_MACHINE = ["--cpu-type=MinorCPU", "--mem-size=512MB", "--cpu-clock=1GHz",
                 "--cacheline-size=64", "--l1i-size=32kB", "--l1i-assoc=4",
                 "--l1d-size=32kB", "--l1d-assoc=4", "--no-l2"]


# -- the board reaches the gem5 command ---------------------------------------------

def test_the_board_reaches_the_golden_and_every_injection(repo, tmp_path, argv):
    path, config = _resolve(repo)
    golden = _golden_argv(tmp_path, argv, path)
    injection = _injection_argv(tmp_path, argv, config)
    for words in (golden, injection):
        assert sorted(_machine_args(words)) == sorted(BOARD_MACHINE), words


def test_a_board_without_l2_runs_without_l2(repo, tmp_path, argv):
    """And says so: a package older than 23.0.3 refuses --no-l2 rather than
    build its own 256kB L2."""
    path, config = _resolve(repo)
    for words in (_golden_argv(tmp_path, argv, path), _injection_argv(tmp_path, argv, config)):
        assert not [w for w in words if w.startswith("--l2-")], words
        assert "--no-l2" in words, words


def test_a_board_with_l2_runs_its_l2(repo, tmp_path, argv):
    board = {**C906, "cache": {**C906["cache"], "l2": {"enabled": True, "size": "128kB",
                                                         "assoc": 16}}}
    path, config = _resolve(repo, board)
    for words in (_golden_argv(tmp_path, argv, path), _injection_argv(tmp_path, argv, config)):
        assert {"--l2-size=128kB", "--l2-assoc=16"} <= set(words), words
        assert "--no-l2" not in words, words


def test_a_cache_section_that_names_no_l2_has_none(repo, tmp_path, argv):
    board = {**C906, "cache": {k: v for k, v in C906["cache"].items() if k != "l2"}}
    _, config = _resolve(repo, board)
    words = _injection_argv(tmp_path, argv, config)
    assert not [w for w in words if w.startswith("--l2-")] and "--no-l2" in words, words


def test_ruby_keeps_its_own_l2_and_takes_the_boards_l1s(repo, tmp_path, argv):
    """MESI_Two_Level always has its L2 controller; the board's L1 geometry
    and line size reach it all the same, on its Golden too."""
    _, config = _resolve(repo, fault="ruby_tbe", simulator_backend="gem5-ruby", num_cores=2,
                         target_registers=None)
    words = _injection_argv(tmp_path, argv, config, target="ruby_tbe")
    assert any(w.endswith("fim_inject_ruby.py") for w in words), words
    assert {"--cpu-type=MinorCPU", "--l1d-assoc=4", "--cacheline-size=64",
            "--l2-size=256kB", "--l2-assoc=8", "--num-cpus=2"} <= set(words), words
    argv.clear()
    sim = Gem5SimulatorController()
    sim.setup({**config, "output_dir": str(tmp_path / "out")})
    sim.run_golden(str(tmp_path / "pingpong_riscv64_gem5.elf"), timeout=60,
                   checkpoint_locations=[])
    assert sorted(_machine_args(argv[0])) == sorted(_machine_args(words)), argv[0]


# -- the order: campaign, board, package default ------------------------------------

def test_the_campaign_beats_the_board(repo, tmp_path, argv):
    path, config = _resolve(repo, cpu_model="TimingSimpleCPU", cpu_clock="2GHz",
                            memory_size="1GB",
                            cache_config={"l1d_size": "64kB", "l2_enabled": True,
                                          "l2_size": "128kB", "l2_assoc": 4})
    words = _injection_argv(tmp_path, argv, config)
    assert {"--cpu-type=TimingSimpleCPU", "--cpu-clock=2GHz", "--mem-size=1GB",
            "--l1d-size=64kB", "--l2-size=128kB", "--l2-assoc=4"} <= set(words), words
    # the fields the campaign leaves out are still the board's
    assert {"--l1d-assoc=4", "--l1i-assoc=4", "--cacheline-size=64"} <= set(words), words
    assert config.origins["cpu_model"].source == "campaign file"
    cache = config.origins["cache_config"]
    assert cache.source == "derived" and cache.derived_from == ("cache_config", "cache")
    assert machine_origin(config, "cpu_model") == "the campaign's cpu_model"
    assert machine_origin(config, "cache_config") == \
        "the campaign's cache_config over board.yaml (cache)"


def test_the_board_beats_the_package_default(repo):
    _, config = _resolve(repo)
    for key, prop in (("cpu_model", "cpu.model"), ("cpu_clock", "cpu.clock"),
                      ("memory_size", "memory.size"), ("cache_config", "cache")):
        origin = config.origins[key]
        assert (origin.source, origin.derived_from) == ("derived", (prop,)), key
        assert origin.where.endswith("board.yaml")
        assert machine_origin(config, key) == f"board.yaml ({prop})"


def test_a_campaign_that_sizes_an_l2_gets_one_on_a_board_without(repo, tmp_path, argv):
    _, config = _resolve(repo, cache_config={"l2_size": "512kB"})
    assert config["cache_config"]["l2_enabled"] is True
    words = _injection_argv(tmp_path, argv, config)
    assert {"--l2-size=512kB", "--l2-assoc=8"} <= set(words), words


def test_without_the_board_the_package_default_stands(repo, tmp_path, argv):
    _, config = _resolve(repo, {"board": {"name": "says nothing for gem5"}})
    words = _injection_argv(tmp_path, argv, config)
    assert sorted(_machine_args(words)) == sorted([
        "--cpu-type=AtomicSimpleCPU", "--mem-size=256MB", "--l1i-size=32kB",
        "--l1i-assoc=2", "--l1d-size=32kB", "--l1d-assoc=2", "--l2-size=256kB",
        "--l2-assoc=8"]), words
    for key in ("cpu_model", "cpu_clock", "cache_config", "memory_size"):
        assert key not in config
        assert machine_origin(config, key) == "the simulator package's default"


def test_a_cache_target_keeps_the_boards_minor_cpu(repo):
    """The Atomic default gives way to TimingSimpleCPU for a cache target;
    a board's MinorCPU is a timing CPU already and stands."""
    _, config = _resolve(repo, fault="cache_l1d", target_registers=None)
    assert config["cpu_model"] == "MinorCPU"
    assert gem5_launch(config).cpu_model == "MinorCPU"


def test_a_boards_atomic_cpu_gives_way_to_a_timing_cpu_for_a_cache_target(repo):
    board = {**C906, "cpu": {**C906["cpu"], "model": "AtomicSimpleCPU"}}
    _, config = _resolve(repo, board, fault="cache_l1d", target_registers=None)
    assert config["cpu_model"] == "TimingSimpleCPU"
    assert machine_origin(config, "cpu_model") == \
        "derived from simulator_backend, fault_target"
    _, register = _resolve(repo, board)
    assert register["cpu_model"] == "AtomicSimpleCPU"


# -- cache_set and cache_way check what gem5 is given ---------------------------------

def _cache_campaign(root, **changes):
    from fim.campaigns.cache_campaign import CacheCampaign
    path, _ = _resolve(root, fault="cache_l1d", target_registers=None, num_workers=1,
                       **changes)
    return CacheCampaign(str(path))


def test_cache_set_and_way_are_checked_against_the_cache_gem5_is_given(repo):
    from fim.campaigns.base_campaign import CampaignExecutionError
    # The board's L1D: 32kB / (64 B x 4 ways) = 128 sets of 4 ways. Way 3
    # exists there; the package's 2-way default would have refused it.
    _cache_campaign(repo, cache_set=127, cache_way=3)
    with pytest.raises(CampaignExecutionError, match=r"cache_set=200 .*n_sets=128"):
        _cache_campaign(repo, cache_set=200)
    # The campaign's own L1D is what gem5 builds, so it is what is checked.
    _cache_campaign(repo, cache_set=200, cache_way=0, cache_config={"l1d_size": "64kB"})
    with pytest.raises(CampaignExecutionError,
                       match=r"cache_way=3 .*the campaign's cache_config over board.yaml"):
        _cache_campaign(repo, cache_way=3, cache_config={"l1d_assoc": 2})


def test_cache_l2_is_refused_on_a_machine_without_l2(repo):
    _, config = _resolve(repo, fault="cache_l2", target_registers=None)
    with pytest.raises(CampaignSetupError, match=r"no L2 cache .*board.yaml \(cache\)"):
        create_simulator_controller(config)
    _, with_l2 = _resolve(repo, fault="cache_l2", target_registers=None,
                          cache_config={"l2_enabled": True})
    assert isinstance(create_simulator_controller(with_l2), Gem5SimulatorController)


# -- emulation: is QEMU's ---------------------------------------------------------------

def test_emulation_reaches_no_gem5_command(repo, tmp_path, argv):
    """The board states its QEMU machine, CPU, memory and two harts. None
    of it reaches gem5: not as a key, not as the Ruby run's CPU count."""
    path, config = _resolve(repo, fault="ruby_tbe", simulator_backend="gem5-ruby",
                            target_registers=None)
    assert not {"qemu_machine", "qemu_cpu", "qemu_memory", "num_cores"} & set(config)
    words = _golden_argv(tmp_path, argv, path) + \
        _injection_argv(tmp_path, argv, config, target="ruby_tbe")
    text = " ".join(words)
    for qemu in ("icicle", "c906fdv", "2G", "--num-cpus"):
        assert qemu not in text, (qemu, text)


def test_a_qemu_campaign_still_takes_its_machine_from_emulation(repo):
    _, config = _resolve(repo, simulator_backend="qemu", injection_mode="breakpoint")
    assert (config["qemu_machine"], config["qemu_cpu"], config["num_cores"]) == \
        ("microchip-icicle-kit", "c906fdv", 2)
    assert not {"cpu_model", "cpu_clock", "cache_config", "memory_size"} & set(config)


# -- the start line and the Provenance -------------------------------------------------

def test_the_start_line_names_the_machine_and_who_chose_it(repo):
    from fim.cli import _what_runs
    _, config = _resolve(repo)
    lines = _what_runs(config)
    assert lines[0].startswith(f"simulator: {PACKAGE} (docker), pinned by the template's")
    assert lines[1] == ("machine: cpu MinorCPU at 1GHz, L1I 32kB 4-way, L1D 32kB 4-way, "
                        "no L2, 64 B lines, 512MB memory (board.yaml)")


def test_the_start_line_names_a_campaign_value_where_it_stands(repo):
    from fim.cli import _what_runs
    _, config = _resolve(repo, cpu_model="TimingSimpleCPU")
    assert _what_runs(config)[1] == (
        "machine: cpu TimingSimpleCPU (the campaign's cpu_model), 1GHz, L1I 32kB 4-way, "
        "L1D 32kB 4-way, no L2, 64 B lines, 512MB memory (board.yaml)")


def test_the_start_line_names_the_harts_and_a_memory_model_other_than_gem5s(repo):
    """Two harts and NVMain main memory are the campaign's, not the board's,
    and the start line says so."""
    from fim.cli import _what_runs
    _, config = _resolve(repo, fault="ruby_tbe", simulator_backend="gem5-ruby", num_cores=2,
                         target_registers=None, mem_backend="nvmain",
                         nvmain_config="nvmain/PCM_ISSCC_2012_4GB.config")
    assert _what_runs(config)[1] == (
        "machine: cpu MinorCPU at 1GHz (board.yaml), 2 harts (the campaign's num_cores), "
        "L1I 32kB 4-way, L1D 32kB 4-way, Ruby's L2 256kB 8-way, 64 B lines, 512MB memory "
        "(board.yaml), NVMain PCM_ISSCC_2012_4GB.config (the campaign's mem_backend)")


def test_the_provenance_records_the_machine_and_who_chose_it(repo, tmp_path, argv):
    from fim.campaigns.base_campaign import BaseCampaign

    class Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "a0")

    elf = repo / "benchmarks" / "fibonacci" / "build" / "fibonacci_riscv64_gem5.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"\x7fELF")
    path, _ = _resolve(repo, cpu_clock="2GHz", output_dir="results")
    campaign = Campaign(str(path))
    campaign.setup()
    rs = campaign.resolved_simulator
    assert (rs["simulator"], rs["form"], rs["image"]) == (
        PACKAGE, "docker", "hfim-sim-gem5:23.0.3")
    assert (rs["cpu"], rs["cpu_from"]) == ("MinorCPU", "board.yaml (cpu.model)")
    assert (rs["cpu_clock"], rs["cpu_clock_from"]) == ("2GHz", "the campaign's cpu_clock")
    assert (rs["memory"], rs["memory_from"]) == ("512MB", "board.yaml (memory.size)")
    assert rs["caches_from"] == "board.yaml (cache)"
    assert rs["caches"] == {"line_size": 64, "l1i_size": "32kB", "l1i_assoc": 4,
                            "l1d_size": "32kB", "l1d_assoc": 4, "l2_enabled": False}


def test_the_machine_text_of_a_plain_configuration_reads_the_board(repo, tmp_path):
    """A configuration the Resolver did not see (a worker's, a test's) reads
    the board where the launch reads it."""
    _board(repo, C906)
    config = {"simulator_backend": "gem5", "fault_target": "register",
              "board_spec": str(repo / "board.yaml"), "cache_config": {"l1d_assoc": 8}}
    text = machine_text(gem5_launch(config), config)
    assert text == ("cpu MinorCPU at 1GHz (board.yaml), L1I 32kB 4-way, L1D 32kB 8-way, "
                    "no L2, 64 B lines (the campaign's cache_config over board.yaml), "
                    "512MB memory (board.yaml)")


# -- a campaign's own board_spec ----------------------------------------------------

def test_a_campaigns_board_spec_is_read_from_the_repository_wherever_the_run_starts(
        repo, tmp_path, monkeypatch):
    """A relative board_spec was read against the working directory before
    it was rooted at the repository, so a run started elsewhere took nothing
    from the board and said nothing."""
    (repo / "boards").mkdir()
    (repo / "boards" / "other.yaml").write_text(yaml.safe_dump(
        {**C906, "cpu": {**C906["cpu"], "model": "TimingSimpleCPU"}}))
    _board(repo, C906)
    path = repo / "campaigns" / f"c{next(_names)}.yaml"
    path.write_text(yaml.safe_dump({**CAMPAIGN, "board_spec": "boards/other.yaml"}))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    config = load_config(str(path))
    assert config["board_spec"] == str((repo / "boards" / "other.yaml").resolve())
    assert config["cpu_model"] == "TimingSimpleCPU"
    assert config["cache_config"]["l1d_assoc"] == 4


def test_a_board_spec_that_is_not_there_is_said(repo):
    _board(repo, C906)
    path = repo / "campaigns" / f"c{next(_names)}.yaml"
    path.write_text(yaml.safe_dump({**CAMPAIGN, "board_spec": "boards/missing.yaml"}))
    with pytest.warns(UserWarning, match="boards/missing.yaml: no such file"):
        load_config(str(path))
