# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The same code gets the same Golden key.

The two builds of tests/rb/test_reproducible_sdk_build.py, from directories
whose absolute paths differ, must give one Build key and one Golden key;
a one-line source change must move both.
"""
import contextlib
from pathlib import Path

import pytest
import yaml

from tests.rb.test_reproducible_sdk_build import (IMAGE, NEZHA, SDK, _build, _copy,  # noqa: F401
                                                  builds, pytestmark)

PIN = "hfim-sim-qemu@9.2.3"


def _pinning_another():
    """Warned of when the template copied pins another simulator than the
    campaign does (the nezha template pins hfim-sim-qemu-xuantie,
    whose compiler runs on x86-64 only)."""
    pinned = (yaml.safe_load((NEZHA / "hfim.yaml").read_text()) or {}).get("simulator")
    if pinned and pinned != PIN:
        return pytest.warns(UserWarning, match=f"pins simulator {PIN}")
    return contextlib.nullcontext()


def _keys(repo: Path, monkeypatch):
    """The Build and Golden keys of the template's register campaign in
    `repo`, with the simulator registered under a home of its own."""
    from fim.core.artifacts import PlanRequest
    from fim.core.artifacts.adapters import service_for
    import fim.core.artifacts.adapters.simulator as sim
    home = repo.parent / f"{repo.name}-home"
    pkg = home / "simulators" / "hfim-sim-qemu" / "9.2.3"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "manifest.yaml").write_text(yaml.safe_dump({
        "name": "hfim-sim-qemu", "version": "9.2.3", "core": ">=1.0,<2", "backends": ["qemu"],
        "runtime": {"docker": {"image": IMAGE,
                               "binary": {"riscv64": "/opt/qemu/bin/qemu-system-riscv64"}}}}))
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.setenv("HFIM_SDK", str(SDK))
    monkeypatch.setattr(sim, "docker_image_id", lambda image: "sha256:the-same-image")
    campaign = repo / "campaigns" / "register.yaml"
    campaign.parent.mkdir(exist_ok=True)
    campaign.write_text(yaml.safe_dump({
        "benchmark": "fibonacci", "simulator": PIN, "seed": 7,
        "num_injections": 10, "target_types": ["register"], "target_registers": ["x10"],
        "fault_model": "single_bit_flip", "injection_mode": "icount", "timeout": "auto"}))
    monkeypatch.chdir(repo)
    # The campaign builds in hfim-sim-qemu on purpose, whatever the template
    # pins, so the build runs in the image this test checked for.
    with _pinning_another():
        svc = service_for(campaign, persist_cache=False)
        req = PlanRequest(campaign)
        return svc.record("build", req).key, svc.record("golden", req).key


def test_the_two_builds_have_one_golden_key(builds, monkeypatch):
    assert _keys(builds["a"], monkeypatch) == _keys(builds["b"], monkeypatch)


def test_a_one_line_change_moves_both_keys(builds, monkeypatch, tmp_path):
    c = _copy(tmp_path / "c")
    main = c / "benchmarks" / "fibonacci" / "main.c"
    main.write_text(main.read_text() + "\n/* one more line */ int fim_rb_marker = 1;\n")
    _build(c, "riscv64")
    before = _keys(builds["a"], monkeypatch)
    after = _keys(c, monkeypatch)
    assert after[0] != before[0] and after[1] != before[1]
