# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Artifacts without a Record (Legacy Artifacts). Nothing written by an
older core is reused on trust, and nothing of it is deleted."""
import os
import time

import pytest

from fim.core.artifacts import CheckpointRefused
from tests.artifacts.realrepo import fake_golden_run, tree_state


def test_legacy_build_built_again_once(real, monkeypatch):
    """A Build with no Record was made by an older core with a compiler and
    an SDK nothing records. It is built again once, however its source times
    stand: adopted on source times, a 1.13 ELF built with the host gcc
    would take a Record naming XuanTie's compiler."""
    from fim.cli import _prepare_campaign
    import fim.scripts.run_golden as rg
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    real.build()
    svc = real.svc()
    lc = svc.loader.load(real.path())
    record = svc.store.build_record_path(svc.outputs.build_dir(lc), svc.program.build_target(lc))
    record.unlink()                              # built by an older core
    action = real.plan().action("build")
    assert action.kind == "build" and action.verdict.status == "legacy"
    assert "built again once" in action.verdict.sentence()
    assert _prepare_campaign(str(real.path()), build=True, golden=True) == 0
    assert record.is_file()                      # the Record of the new build
    # From here content decides: a touched but unchanged source is fine.
    later = time.time() + 100
    os.utime(real.root / "benchmarks/app/src/main.c", (later, later))
    assert real.plan().action("build").kind == "reuse"


def test_flat_legacy_golden_measured_again_and_kept(real):
    real.build()
    flat = real.golden_root()
    flat.mkdir(parents=True)
    (flat / "trace.json").write_text('{"measured_from": {"config_sha256": "x"}}')
    (flat / "expected_output.txt").write_text("old\n")
    before = tree_state(flat)
    action = real.plan().action("golden")
    assert action.kind == "measure_golden" and action.verdict.status == "legacy"
    assert "never reused" in action.verdict.sentence()
    real.measure()
    assert all(a == "reuse" for a in real.kinds().values())
    after = tree_state(flat)
    assert {k: v for k, v in after.items() if k in before} == before


def test_checkpoint_with_an_old_seal_refused(real):
    real.campaign(checkpoint={"anchor": "fim_init"})
    real.ready()
    k = real.keys()
    old = real.root / "golden" / "app" / "legacy-seal"
    (old / "checkpoints").mkdir(parents=True)
    (old / "checkpoints" / "SEAL").write_text("elf_sha256=abc\nanchor_addr=0x80000034\n")
    (old / "snapshot.qcow2").write_bytes(b"QFI")
    with pytest.raises(CheckpointRefused, match="sealed by an older core"):
        real.svc().verify_checkpoint(real.request(), old / "checkpoints")
    assert k["checkpoint"]                       # the keyed one is untouched
