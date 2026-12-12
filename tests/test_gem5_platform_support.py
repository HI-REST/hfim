# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A simulator package declares what each of its platforms supports.

A gem5 package may say, under `platforms.<name>` in its manifest, which
faults, which optional caches and whether observable outputs a platform's
scripts accept. `hfim run` checks the campaign against that declaration
before it builds anything, and gem5_launch checks it again when the campaign
starts, instead of gem5 refusing inside its process after the build and the
Golden run. A package that declares nothing, and a campaign that names its
own scripts, are not checked. No platform name is known to core.
"""

import shutil
import textwrap
from pathlib import Path

import pytest
import yaml

from fim.core.configuration import resolver

FIXTURE = Path(__file__).parent / "configuration" / "fixtures" / "resolution_repo"

MANIFEST = textwrap.dedent("""\
    name: hfim-sim-gem5
    version: 23.2.0
    core: ">=1.1,<2"
    backends: [gem5, gem5-ruby]
    sdk:
      build_target: gem5-se
    configs:
      golden: integration/configs/fim_golden.py
      inject: integration/configs/fim_inject.py
      golden_board: integration/configs/fim_golden_board.py
      inject_board: integration/configs/fim_inject_board.py
    runtime:
      docker:
        image: hfim-sim-gem5:23.2.0
        binary:
          gem5: /opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt
        root: /opt/hfim-sim-gem5
    """)

DECLARATION = textwrap.dedent("""\
    platforms:
      board:
        faults: [register, cache_l1d, cache_l1i]
        caches: [l1d, l1i]
        observable_outputs: false
    """)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    dst = tmp_path / "repo"
    shutil.copytree(FIXTURE, dst)
    monkeypatch.chdir(dst)
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE", "HFIM_SIM_GEM5",
                "FIM_GEM5_BINARY", "FIM_GEM5_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    yield dst
    resolver.unpin()


def _campaign(repo: Path, declared: bool = True, **keys) -> str:
    pkg = repo / "pkg"
    pkg.mkdir(exist_ok=True)
    (pkg / "manifest.yaml").write_text(MANIFEST + (DECLARATION if declared else ""))
    cfg = {"benchmark": "app", "simulator_backend": "gem5", "seed": 1,
           "num_injections": 2, "fault_model": "single_bit_flip", "timeout": 60,
           "serial_pty": False, "simulator": "hfim-sim-gem5@23.2.0",
           "simulator_manifest": str(pkg / "manifest.yaml"), "runtime": "docker",
           "gem5_platform": "board",
           # The platform's board has no L2 (gem5 builds one unless told).
           "cache_config": {"l2_enabled": False}}
    cfg.update(keys)
    path = repo / "campaigns" / "platform.yaml"
    path.write_text(yaml.safe_dump(cfg))
    return "campaigns/platform.yaml"


def _run_refusal(campaign: str):
    """What `hfim run` says before it builds: the refusal, or None."""
    from fim.cli import _RunRefused, _resolve_for_run
    try:
        _resolve_for_run(campaign, [])
    except _RunRefused as e:
        return str(e)
    return None


MEMORY = dict(fault="memory", target_symbol="result", observable_outputs=None)
REGISTER = dict(fault="register", target_registers=["a0"], observable_outputs=None)


def test_hfim_run_refuses_a_fault_the_platform_does_not_support(repo):
    refused = _run_refusal(_campaign(repo, **MEMORY))
    assert refused is not None
    assert "fault memory is not supported on gem5_platform board" in refused
    assert "hfim-sim-gem5@23.2.0 lists register, cache_l1d, cache_l1i" in refused


def test_hfim_run_refuses_an_l2_on_a_platform_without_one(repo):
    refused = _run_refusal(_campaign(repo, cache_config={"l2_size": "256kB", "l2_assoc": 8},
                                     **REGISTER))
    assert refused is not None and "gem5 would build l2" in refused


def test_hfim_run_refuses_observable_outputs_the_platform_does_not_compare(repo):
    refused = _run_refusal(_campaign(repo, observable_outputs={"variables": [
        {"name": "result", "type": "int"}]}, fault="register", target_registers=["a0"]))
    assert refused is not None and "observable_outputs are not supported" in refused


def test_hfim_run_refuses_the_default_l2_on_a_platform_without_one(repo):
    refused = _run_refusal(_campaign(repo, cache_config=None, **REGISTER))
    assert refused is not None and "gem5 would build l2" in refused


def test_a_supported_campaign_runs(repo):
    assert _run_refusal(_campaign(repo, **REGISTER)) is None
    assert _run_refusal(_campaign(repo, fault="cache_l1d", observable_outputs=None)) is None


def test_a_package_that_declares_nothing_is_not_checked(repo):
    assert _run_refusal(_campaign(repo, declared=False, **MEMORY)) is None


def test_the_campaign_start_makes_the_same_check(repo):
    """gem5_launch, which every gem5 controller is built from, refuses too."""
    from fim import __version__
    from fim.core.gem5_launch import gem5_launch
    from fim.core.simulator_manifest import SimulatorManifestError, resolve_simulator
    config = resolver.resolve(_campaign(repo, **MEMORY))
    with pytest.raises(SimulatorManifestError, match="fault memory is not supported"):
        gem5_launch(config, resolve_simulator(config, __version__))


def test_explicit_scripts_are_not_checked(repo):
    from fim.core.gem5_launch import gem5_launch
    launch = gem5_launch({"simulator_backend": "gem5", "fault_target": "memory",
                          "gem5_platform": "board", "observable_outputs": {"variables": []},
                          "golden_config": "/s/golden_board.py",
                          "inject_config": "/s/inject_board.py"})
    assert launch.inject_config == "/s/inject_board.py"


def test_a_malformed_declaration_is_named(repo):
    from fim import __version__
    from fim.core.simulator_manifest import (SimulatorManifestError, platform_support,
                                             resolve_simulator)
    path = _campaign(repo, **REGISTER)
    (repo / "pkg" / "manifest.yaml").write_text(
        MANIFEST + "platforms:\n  board:\n    faults: register\n")
    sim = resolve_simulator(resolver.resolve(path), __version__)
    with pytest.raises(SimulatorManifestError, match="platforms.board.faults must be a list"):
        platform_support(sim, "board")


def test_a_trailing_no_l2_in_gem5_args_turns_the_l2_off(repo):
    """gem5_args come after the cache options core writes, so a --no-l2
    there leaves gem5 without an L2: the campaign runs."""
    assert _run_refusal(_campaign(repo, cache_config=None, gem5_args=["--no-l2"],
                                  **REGISTER)) is None


def test_each_level_of_an_explicit_cache_sweep_is_checked(repo):
    refused = _run_refusal(_campaign(repo, fault="cache_l1d", observable_outputs=None,
                                     cache_level_sweep=["l1d", "l2"]))
    assert refused is not None and "fault cache_l2 is not supported" in refused


def test_hfim_prepare_refuses_before_the_build(repo, monkeypatch):
    """A Server prepares every campaign of a Submission with `hfim prepare`:
    it stops there too, before it builds or measures a Golden."""
    import argparse
    from fim import cli
    monkeypatch.setenv("HFIM_WORKSPACE", str(repo.parent / "workspace"))
    monkeypatch.setattr(cli, "_build_local", lambda args: pytest.fail("built"))
    monkeypatch.setattr(cli, "_golden_local", lambda args: pytest.fail("measured a Golden"))
    monkeypatch.setattr(cli, "_prepare_campaign", lambda *a, **k: pytest.fail("prepared"))
    rc = cli._cmd_prepare(argparse.Namespace(
        campaign=_campaign(repo, **MEMORY), json=False, no_build=False, no_golden=False,
        allow_stale=False))
    assert rc == 1
