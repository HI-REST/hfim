# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A batch file: several campaigns that share a configuration.

hfim-server has dispatched these for a while; the core tool reads the same
file so a sweep written once runs in either place. The merge order is the
server's: an entry's keys win over defaults, and both win over keys stated
once for the whole file.
"""
import pytest

from fim.utils.config import (
    ConfigValidationError,
    apply_defaults,
    expand_batch,
    is_batch_config,
    validate_config,
)


def test_a_single_campaign_is_not_a_batch():
    assert not is_batch_config({"benchmark": "fibonacci", "seed": 7})


def test_a_file_with_campaigns_is_a_batch():
    assert is_batch_config({"campaigns": [{"benchmark": "fibonacci"}]})


def test_entries_inherit_defaults():
    batch = {"defaults": {"seed": 7, "num_injections": 10},
             "campaigns": [{"benchmark": "a"}, {"benchmark": "b"}]}
    a, b = expand_batch(batch)
    assert a["seed"] == b["seed"] == 7
    assert a["benchmark"] == "a" and b["benchmark"] == "b"


def test_an_entry_overrides_a_default():
    batch = {"defaults": {"seed": 7},
             "campaigns": [{"benchmark": "a"}, {"benchmark": "b", "seed": 99}]}
    a, b = expand_batch(batch)
    assert a["seed"] == 7
    assert b["seed"] == 99


def test_keys_outside_defaults_reach_every_entry():
    """A batch states simulator and the like once, at the top, rather than
    inside defaults. Those have to reach the entries too, or a sweep that
    names its simulator resolves nothing."""
    batch = {"simulator": "hfim-sim-qemu@9.2.3",
             "campaign_name": "sweep",
             "defaults": {"seed": 7},
             "campaigns": [{"benchmark": "a"}]}
    entry, = expand_batch(batch)
    assert entry["simulator"] == "hfim-sim-qemu@9.2.3"


def test_injections_is_accepted_for_num_injections():
    """The batch vocabulary is a benchmark's, not a campaign's."""
    batch = {"defaults": {"injections": 25}, "campaigns": [{"benchmark": "a"}]}
    entry, = expand_batch(batch)
    assert entry["num_injections"] == 25
    assert "injections" not in entry


def test_an_explicit_num_injections_is_left_alone():
    batch = {"defaults": {"injections": 25, "num_injections": 3},
             "campaigns": [{"benchmark": "a"}]}
    entry, = expand_batch(batch)
    assert entry["num_injections"] == 3


def test_a_batch_without_entries_is_rejected():
    with pytest.raises(ConfigValidationError, match="non-empty"):
        expand_batch({"defaults": {"seed": 7}, "campaigns": []})


def test_a_non_mapping_entry_is_rejected():
    with pytest.raises(ConfigValidationError, match="campaigns\\[1\\]"):
        expand_batch({"campaigns": [{"benchmark": "a"}, "fibonacci"]})


def test_the_sweep_from_the_issue_expands_into_valid_campaigns():
    """The file that reported this missing: one benchmark, three fault
    routings. Each entry has to stand on its own as a campaign, because
    that is how each one is run."""
    batch = {
        "campaign_name": "fibonacci-batch",
        "simulator": "hfim-sim-qemu@9.2.3",
        "simulator_backend": "qemu",
        "defaults": {
            "seed": 7, "injections": 10, "workers": 1,
            "injection_mode": "icount", "timeout": 4,
            "fault_model": "single_bit_flip",
        },
        "campaigns": [
            {"benchmark": "fibonacci", "fault": "register",
             "target_registers": ["x10", "x11"]},
            {"benchmark": "fibonacci", "fault": "memory", "section": ".bss"},
            {"benchmark": "fibonacci", "fault": "memory", "section": ".data"},
        ],
    }
    entries = expand_batch(batch)
    assert len(entries) == 3
    for entry in entries:
        validate_config(apply_defaults(entry))


# -- the run loop --------------------------------------------------------

def test_every_entry_runs_even_though_a_campaign_exits_the_process(tmp_path,
                                                                  monkeypatch):
    """run_campaign calls sys.exit when it finishes, which is right for one
    campaign and ended the batch after its first entry: the process was gone
    before the second was written. The loop has to survive that."""
    import yaml

    import fim.cli as cli

    batch = tmp_path / "sweep.yaml"
    batch.write_text(yaml.safe_dump({
        "defaults": {"seed": 1},
        "campaigns": [{"benchmark": "a"}, {"benchmark": "b"},
                      {"benchmark": "c"}],
    }))

    seen = []

    def fake_run(ns):
        with open(ns.campaign) as fh:
            seen.append(yaml.safe_load(fh)["benchmark"])
        raise SystemExit(0)

    monkeypatch.setattr(cli, "_cmd_run", fake_run)
    rc = cli._run_batch(str(batch), [], build=True, golden=True)
    assert seen == ["a", "b", "c"]
    assert rc == 0


def test_a_failing_entry_does_not_stop_the_rest(tmp_path, monkeypatch):
    """Half a sweep is worth more than none, and the exit code still says
    something failed."""
    import yaml

    import fim.cli as cli

    batch = tmp_path / "sweep.yaml"
    batch.write_text(yaml.safe_dump({
        "campaigns": [{"benchmark": "a"}, {"benchmark": "b"},
                      {"benchmark": "c"}],
    }))

    seen = []

    def fake_run(ns):
        with open(ns.campaign) as fh:
            name = yaml.safe_load(fh)["benchmark"]
        seen.append(name)
        return 1 if name == "b" else 0

    monkeypatch.setattr(cli, "_cmd_run", fake_run)
    rc = cli._run_batch(str(batch), [], build=True, golden=True)
    assert seen == ["a", "b", "c"]
    assert rc == 1


def test_the_temporary_entry_files_are_cleaned_up(tmp_path, monkeypatch):
    import yaml

    import fim.cli as cli

    batch = tmp_path / "sweep.yaml"
    batch.write_text(yaml.safe_dump({"campaigns": [{"benchmark": "a"}]}))
    monkeypatch.setattr(cli, "_cmd_run", lambda ns: 0)
    cli._run_batch(str(batch), [], build=True, golden=True)
    assert list(tmp_path.glob(".hfim-batch-*")) == []


def test_explaining_a_batch_explains_each_entry_and_runs_none(tmp_path, monkeypatch):
    """`hfim run --explain <batch>` dropped --explain on the way to the
    entries, so it ran the whole sweep: QEMU, GDB and every injection."""
    import argparse

    import yaml

    import fim.cli as cli
    import fim.scripts.run_campaign as run_campaign

    batch = tmp_path / "sweep.yaml"
    batch.write_text(yaml.safe_dump({"campaigns": [{"benchmark": "a"}, {"benchmark": "b"}]}))
    asked = []

    def prepare(campaign, build, golden, allow_stale, explain, resolved_path):
        asked.append((yaml.safe_load(open(campaign))["benchmark"], explain, allow_stale))
        return 0

    def ran():
        raise AssertionError("an explain ran a campaign")

    monkeypatch.setattr(cli, "_prepare_campaign", prepare)
    monkeypatch.setattr(run_campaign, "main", ran)
    rc = cli._cmd_run(argparse.Namespace(campaign=str(batch), rest=["--explain", "--allow-stale"],
                                         no_build=False, no_golden=False, local=True))
    assert rc == 0
    assert asked == [("a", True, True), ("b", True, True)]
