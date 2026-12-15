# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The `hfim run` path of a gem5 campaign.

- The campaign hands its resolved ELF to the gem5 controller. elf_path in
  the loaded configuration is None unless a campaign states one, and an
  injection started with it would run gem5 with an empty --cmd, an
  infrastructure failure.
- The observable variables are sized from the symbol table, as on QEMU.
  DWARF reports the element size of a global array on this toolchain:
  fibonacci's `result` (unsigned long[64]) would be dumped as its first 8
  bytes, so a corrupted later entry would read as masked.
"""

import yaml

import fim.core as core
from fim.campaigns.register_campaign import RegisterCampaign
from fim.core import gem5_observable


class _Recorder:
    """A gem5 SimulatorController that records the configuration it is set
    up with, and runs nothing."""

    launch = None
    simulator = None

    def __init__(self):
        self.config = None

    def setup(self, config):
        self.config = config


def test_the_campaign_hands_its_elf_to_the_gem5_controller(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    elf = root / "benchmarks" / "fibonacci" / "build" / "fibonacci_riscv64_gem5.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"\x7fELF")
    campaign = root / "campaigns" / "register.yaml"
    campaign.write_text(yaml.safe_dump({
        "benchmark": "fibonacci", "simulator_backend": "gem5", "seed": 7,
        "num_injections": 1, "target_types": ["register"], "target_registers": ["x10"],
        "fault_model": "single_bit_flip", "timeout": 60,
        "output_dir": str(tmp_path / "results"),
        "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}))
    monkeypatch.chdir(tmp_path)
    recorder = _Recorder()
    monkeypatch.setattr(core, "create_simulator_controller", lambda config: recorder)
    c = RegisterCampaign(str(campaign))
    c.setup()
    assert recorder.config is not None
    assert recorder.config["elf_path"] == str(elf)


class _Parser:
    """An ELF whose `result` is a 512-byte array in the symbol table and an
    8-byte element in DWARF, as gcc's riscv64 build of fibonacci is."""

    def __init__(self, path, *, full_dwarf_extent):
        assert full_dwarf_extent

    def get_object_symbol(self, name):
        if name != "result":
            raise KeyError(name)
        return 0x77400, 512, True

    def get_variable_info(self, name):
        return {"address": 0x77400, "size": 8, "type": "unsigned long"}

    def get_symbol_address(self, name):
        return 0x77400


def test_an_array_observable_is_dumped_whole(monkeypatch):
    monkeypatch.setattr(gem5_observable, "ELFParser", _Parser)
    spec = gem5_observable.resolve_observable_vars(
        "fibonacci_riscv64_gem5.elf", {"variables": [{"name": "result"}]})
    assert spec == "result:0x77400:512"


def test_dwarf_sizes_a_symbol_the_table_gives_no_size(monkeypatch):
    class _NoSize(_Parser):
        def get_object_symbol(self, name):
            return 0x77400, 0, True
    monkeypatch.setattr(gem5_observable, "ELFParser", _NoSize)
    spec = gem5_observable.resolve_observable_vars(
        "x.elf", {"variables": [{"name": "result"}]})
    assert spec == "result:0x77400:8"


class _Runner:
    """A CampaignRunner whose every injection was an infrastructure failure."""

    message = ("infrastructure failure: simulator aborted before any fault was written\n"
               "src/base/loader/image_file_data.cc:110: fatal: fatal condition fd < 0 "
               "occurred: Failed to open file .")

    def __init__(self, config, options=None):
        from fim.core.configuration.run_context import RunContext
        self.run_context = RunContext()
        self.output_dir = "results/c"
        self.injected_nothing = None

    def run(self, shared_campaign_id=None):
        self.injected_nothing = self.message
        return "c"


def test_a_run_that_injected_nothing_does_not_exit_as_measured(tmp_path, monkeypatch, capsys):
    """That first run exited 0 with 10 of 10 rows infrastructure_failure."""
    import sys
    from fim.scripts import run_campaign
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    campaign = root / "campaigns" / "register.yaml"
    campaign.write_text(yaml.safe_dump({
        "benchmark": "fibonacci", "simulator_backend": "gem5", "seed": 7,
        "num_injections": 1, "target_types": ["register"], "target_registers": ["x10"],
        "fault_model": "single_bit_flip", "timeout": 60}))
    monkeypatch.chdir(root)
    monkeypatch.setattr(run_campaign, "CampaignRunner", _Runner)
    monkeypatch.setattr(sys, "argv", ["run_campaign", str(campaign)])
    try:
        run_campaign.main()
        rc = 0
    except SystemExit as e:
        rc = e.code
    assert rc == 1
    out = capsys.readouterr().out
    assert "No fault was injected: every injection is an infrastructure failure" in out
    assert "fatal: fatal condition fd < 0 occurred: Failed to open file ." in out
