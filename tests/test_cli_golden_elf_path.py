# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hfim golden finds the ELF where the campaign config says it is.

The campaigns are complete: a file the loader refuses is not read raw for
its elf_path.

A template that builds its ELF outside benchmarks/ (a Zephyr image, for
instance) names it with elf_path. The golden must not send such a
benchmark to the SDK build just because benchmarks/<name> does not exist.
"""
import argparse

from fim import cli


def test_golden_uses_the_configs_elf_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "zephyr.elf").write_bytes(b"\x7fELF")
    cfg = tmp_path / "campaign.yaml"
    cfg.write_text('benchmark: "zephyr_pi"\nelf_path: "build/zephyr.elf"\nseed: 1\nnum_injections: 1\ntarget_types: [register]\ntarget_registers: [a0]\nfault_model: single_bit_flip\ntimeout: 10\n')

    built, ran = [], []
    monkeypatch.setattr(cli, "_build_local", lambda a: built.append(a) or 0)
    import fim.scripts.run_golden as rg
    monkeypatch.setattr(rg, "main", lambda: ran.append(True) or 0)

    rc = cli._cmd_golden(argparse.Namespace(
        benchmark="zephyr_pi", rest=["--config", str(cfg)]))
    assert rc == 0
    assert built == []
    assert ran == [True]


def test_golden_still_builds_a_missing_elf(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "campaign.yaml"
    cfg.write_text('benchmark: "fib"\nseed: 1\nnum_injections: 1\ntarget_types: [register]\ntarget_registers: [a0]\nfault_model: single_bit_flip\ntimeout: 10\n')
    built = []
    monkeypatch.setattr(cli, "_build_local", lambda a: built.append(a) or 1)
    rc = cli._cmd_golden(argparse.Namespace(
        benchmark="fib", rest=["--config", str(cfg)]))
    assert rc == 1 and len(built) == 1


def test_run_golden_takes_elf_path_from_the_config(tmp_path, monkeypatch):
    import sys
    import fim.scripts.run_golden as rg
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    elf = tmp_path / "out" / "zephyr.elf"
    elf.write_bytes(b"\x7fELF")
    cfg = tmp_path / "campaign.yaml"
    cfg.write_text(f'benchmark: "zephyr_pi"\nelf_path: "{elf}"\nseed: 1\nnum_injections: 1\ntarget_types: [register]\ntarget_registers: [a0]\nfault_model: single_bit_flip\ntimeout: 10\n')
    seen = {}

    class Stop(Exception):
        pass

    def fake_runner(*a, **kw):
        seen["elf"] = kw.get("elf_path", a[0] if a else None)
        raise Stop
    monkeypatch.setattr(rg, "GoldenRunner", fake_runner, raising=False)
    monkeypatch.setattr(sys, "argv", ["run_golden", "zephyr_pi", "--config", str(cfg)])
    try:
        rg.main()
    except Stop:
        pass
    assert seen.get("elf") == str(elf)
