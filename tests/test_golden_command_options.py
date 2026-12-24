# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim golden --config` never publishes under another campaign's key.

The key is computed from the campaign. A program, a simulator or a
checkpoint given on the command line is either part of the resolved campaign
(so it is in the key) or refused before anything is measured.
"""
import sys

import pytest

import fim.scripts.run_golden as rg
from fim.core.artifacts.hashing import hash_bytes
from fim.core.artifacts.store import RECORD_FILE, read_record
from fim.core.configuration.resolver import unpin
from tests.artifacts.realrepo import RealRepo, _exe, fake_golden_run


@pytest.fixture
def real(tmp_path, monkeypatch):
    repo = RealRepo(tmp_path, monkeypatch)
    repo.build()
    fake_golden_run.calls.clear()
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    yield repo
    unpin()


def _golden(real, monkeypatch, *options):
    monkeypatch.setattr(sys, "argv", ["run_golden", "app", "--config", str(real.path()), *options])
    return rg.main()


def _published(real):
    root = real.golden_root()
    return sorted(d.name for d in root.iterdir() if (d / RECORD_FILE).is_file()) \
        if root.is_dir() else []


def _gem5(real, monkeypatch):
    """The campaign on gem5, with a binary of the machine's own."""
    own = _exe(real.tmp / "own" / "gem5.opt", "#!/bin/sh\n# own\n")
    monkeypatch.setenv("FIM_GEM5_BINARY", str(own))
    real.campaign(simulator_backend="gem5", simulator=None, qemu_machine=None, num_cores=None,
                  injection_mode=None, firmware_path=None, sd_image_path=None)


def test_another_program_is_refused(real, monkeypatch):
    other = real.tmp / "other.elf"
    other.write_bytes(b"ELF of another program")
    assert _golden(real, monkeypatch, "--elf", str(other)) == 1
    assert fake_golden_run.calls == [] and _published(real) == []


def test_the_campaigns_own_program_is_accepted(real, monkeypatch):
    copy = real.tmp / "copy.elf"
    copy.write_bytes((real.root / real.elf).read_bytes())
    for elf in (real.root / real.elf, copy):
        assert _golden(real, monkeypatch, "--elf", str(elf)) == 0
    assert _published(real) == [real.keys()["golden"]]


def test_another_qemu_is_refused_and_the_campaigns_own_is_not(real, monkeypatch):
    mine = _exe(real.tmp / "qemu-mine", "#!/bin/sh\n# mine\n")
    other = _exe(real.tmp / "qemu-other", "#!/bin/sh\n# other\n")
    real.campaign(simulator=None, qemu_path=str(mine))
    assert _golden(real, monkeypatch, "--qemu", str(other)) == 1
    assert fake_golden_run.calls == [] and _published(real) == []
    assert _golden(real, monkeypatch, "--qemu", str(mine)) == 0
    assert _published(real) == [real.keys()["golden"]]


def test_a_gem5_binary_given_by_hand_is_the_one_in_the_record(real, monkeypatch):
    _gem5(real, monkeypatch)
    campaigns_key = real.keys()["golden"]
    other = _exe(real.tmp / "other" / "gem5.opt", "#!/bin/sh\n# other\n")
    assert _golden(real, monkeypatch, "--gem5-binary", str(other)) == 0
    [key] = _published(real)
    assert key != campaigns_key
    record = read_record(real.golden_root() / key / RECORD_FILE)
    assert record.value_of("simulator", "gem5") == "native:" + hash_bytes(other.read_bytes())


def test_a_gem5_script_given_by_hand_is_the_one_in_the_record(real, monkeypatch):
    _gem5(real, monkeypatch)
    campaigns_key = real.keys()["golden"]
    script = real.write("sim/my_golden.py", "# mine\n")
    assert _golden(real, monkeypatch, "--gem5-config", str(script)) == 0
    [key] = _published(real)
    assert key != campaigns_key
    record = read_record(real.golden_root() / key / RECORD_FILE)
    assert record.value_of("execution_setup_file", "golden_config") == \
        hash_bytes(script.read_bytes())


def test_the_backend_is_the_campaigns(real, monkeypatch):
    """`hfim golden <b> --config <gem5 campaign>`, as the manual writes it,
    ran QEMU and published its Golden under the gem5 campaign's key."""
    _gem5(real, monkeypatch)
    ran = []
    monkeypatch.setattr(rg, "_measure", lambda args, elf, logger:
                        ran.append(args.backend) or fake_golden_run(args, elf, logger))
    assert _golden(real, monkeypatch, "--backend", "qemu") == 1
    assert ran == [] and _published(real) == []
    assert _golden(real, monkeypatch) == 0
    assert ran == ["gem5"] and _published(real) == [real.keys()["golden"]]


def test_another_checkpoint_is_refused(real, monkeypatch):
    real.campaign(checkpoint_locations=["main"])
    assert _golden(real, monkeypatch, "--checkpoint", "step") == 1
    assert fake_golden_run.calls == [] and _published(real) == []
    assert _golden(real, monkeypatch, "--checkpoint", "main") == 0


def test_a_resolved_run_measures_its_own_key(real, monkeypatch):
    """What `hfim run` passes: the campaign and its resolved.json."""
    from fim.core.configuration.resolver import resolve, write_resolved
    resolved = real.tmp / "resolved.json"
    write_resolved(resolve(str(real.path())), str(real.path()), str(resolved))
    assert _golden(real, monkeypatch, "--resolved", str(resolved)) == 0
    assert _published(real) == [real.keys()["golden"]]
