# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Regression pins: bare-metal SMP under gem5 SE + Ruby.

Offline pins for the mechanisms that make SMP work under SE + Ruby:
clone()-only secondary start, page-table translation of the Ruby target,
and the holder walk.
"""

from __future__ import annotations

import inspect

import pytest

from fim.core.simulator_manifest import find_package_source

PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
CC = (
    PKG / "integration" / "simobjects-fim" / "fim" / "fim_controller.cc"
    if PKG else None
)
RUBY_CFG = PKG / "integration" / "configs" / "fim_inject_ruby.py" if PKG else None


@needs_pkg
def test_no_thread_activation_hack_in_ruby_config():
    """SE-mode secondary contexts start only through clone(); the config
    script must not try to activate system.threads."""
    src = RUBY_CFG.read_text()
    assert "tc.activate()" not in src


@needs_pkg
def test_ruby_target_is_translated_through_the_page_table():
    src = CC.read_text()
    assert "pTable->translate(addr, paddr)" in src
    assert "Ruby target VA" in src


@needs_pkg
def test_holder_walk_skips_absent_and_invalid_copies():
    src = CC.read_text()
    assert "perm != ruby::AccessPermission_NotPresent" in src
    assert "perm != ruby::AccessPermission_Invalid" in src


def test_num_cores_reaches_the_ruby_script():
    from fim.core.gem5_controller import GEM5Controller
    from fim.core import gem5_simulator
    assert "num_cpus" in inspect.signature(GEM5Controller.__init__).parameters
    src = inspect.getsource(GEM5Controller.run_injection)
    assert '--num-cpus=' in src
    # The launch values are derived by gem5_launch, and
    # every GEM5Controller (sequential and parallel) is built from them.
    from fim.core.gem5_launch import gem5_launch
    launch = gem5_launch({"num_cores": 4, "simulator_backend": "gem5-ruby"})
    assert launch.num_cpus == 4 and launch.controller_kwargs()["num_cpus"] == 4
    assert gem5_launch({}).num_cpus == 1


def test_ruby_topology_golden_exists_for_multi_hart():
    from fim.core.gem5_controller import GEM5Controller
    src = inspect.getsource(GEM5Controller.run_golden)
    assert "ruby_golden" in src and "--inject-at-instr=4000000000000" in src


def test_gem5_ruby_is_an_accepted_backend_name():
    from fim.core import VALID_BACKENDS, create_simulator_controller
    from fim.core.gem5_simulator import Gem5SimulatorController
    assert "gem5-ruby" in VALID_BACKENDS
    assert isinstance(create_simulator_controller({"simulator_backend": "gem5-ruby"}), Gem5SimulatorController)
