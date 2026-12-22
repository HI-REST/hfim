# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Checkpoints and early stop (rtl_checkpoints, the package's
`checkpoints: true`), on the real testbench in both forms: in Docker
(skipped without Docker or the image) and natively (skipped without
HFIM_SIM_RTL_NATIVE); tests/rtl_support.py.

The golden takes checkpoints beside its trace.json. A fault run started from
the last one at or before its cycle, and stopped at the first later one
where its whole state is the golden's, must give the record a run from
reset to the end gives: in one process per fault, in a batch, through the
controller and through a Server Job's `run_campaign --inject-index`. A
package without the key, or a campaign that turns it off, runs every row
from reset.
"""
import csv
import json
import shutil

import pytest
import yaml

from fim.core import rtl_protocol as P
from fim.core.rtl_simulator import CHECKPOINTS_FILE, EARLY_STOP
from tests.rtl_support import (
    SUM_ELF, golden_dir_from, image, install_native, install_package, manifest, native_prefix,
    new_controller, rtl_config, write_faultlist,
)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)
from tests.test_rtl_batch import ELF_OPTS, KNOWN, SUM_HEX, _replay
from tests.test_rtl_campaign import _repo, _run

# KNOWN, and bit flips of the seed-42 draw the state forgets soon after (a
# word written before it is read, an operand or decoder register reloaded):
# masked, and cut early.
FAULTS = KNOWN + [
    ("mem_rdata_q", 8, 167, "bitflip"),
    ("reg_op2", 30, 621, "bitflip"),
    ("decoded_imm_j", 18, 347, "bitflip"),
    ("cpuregs[13]", 15, 167, "bitflip"),
    ("alu_out_q", 30, 158, "bitflip"),
    ("decoded_imm", 7, 400, "bitflip"),       # differs to the end: runs to the end
]


@pytest.fixture(params=["docker", "native"])
def form(request):
    if request.param == "docker":
        return image(), manifest()["runtime"]["docker"]["binary"]["riscv32"]
    return None, str(native_prefix() / "bin" / "hfim-rtl-picorv32")


def _golden_checkpoints(form, tmp_path, program=str(SUM_ELF), **opts):
    ref, binary = form
    opts = dict(ELF_OPTS, **opts) if program == str(SUM_ELF) else opts
    path = tmp_path / CHECKPOINTS_FILE
    golden = P.run(P.argv(ref, binary, program, checkpoints_out=True, **dict(opts, max_cycles=10**6)),
                   timeout=60, checkpoints_to=str(path))
    return golden, path


def _plain(record):
    return json.dumps({k: v for k, v in record.items() if k != "checkpoint"})


def test_split_checkpoints():
    blob = b"HFIMCKP1\n\x00hfim-checkpoints 3\n\xff"
    out = b"hfim-checkpoints %d\n" % len(blob) + blob + b"\n" + b'{"protocol": 1}\n'
    assert P.split_checkpoints(out) == (b'{"protocol": 1}\n', blob)
    assert P.split_checkpoints(b"warn\n" + out) == (b'warn\n{"protocol": 1}\n', blob)
    assert P.split_checkpoints(b'{"protocol": 1}\n') == (b'{"protocol": 1}\n', None)
    # Cut short: not a checkpoint file.
    assert P.split_checkpoints(out[:30])[1] is None


def test_a_golden_takes_checkpoints_and_its_record_is_unchanged(form, tmp_path):
    ref, binary = form
    golden, path = _golden_checkpoints(form, tmp_path)
    plain = P.run(P.argv(ref, binary, str(SUM_ELF), **dict(ELF_OPTS, max_cycles=10**6)), timeout=60)
    assert json.dumps(golden.record) == json.dumps(plain.record)
    data = path.read_bytes()
    assert data[:8] == b"HFIMCKP1"
    # 851 cycles: the interval doubles to 16, 54 checkpoints (0 to 848).
    every, count = int.from_bytes(data[24:32], "little"), int.from_bytes(data[32:36], "little")
    assert (every, count) == (16, 54)


def test_a_row_from_a_checkpoint_is_the_row_from_reset(form, tmp_path):
    """One process per fault and a batch, with and without checkpoints:
    every record the same but for its `checkpoint` field, stuck-at faults
    and faults after the end included; and the masked bit flips cut."""
    ref, binary = form
    _, path = _golden_checkpoints(form, tmp_path)
    cut = 0
    batch = P.Batch(ref, binary, str(SUM_ELF), checkpoints=str(path), early_stop=EARLY_STOP,
                    **ELF_OPTS)
    try:
        for fault in FAULTS:
            alone = P.run(P.argv(ref, binary, str(SUM_ELF), fault=fault, **ELF_OPTS), timeout=60)
            ck = P.run(P.argv(ref, binary, str(SUM_ELF), fault=fault, checkpoints=str(path),
                              early_stop=EARLY_STOP, **ELF_OPTS), timeout=60)
            got = batch.run(fault, timeout=60)
            assert _plain(ck.record) == _plain(alone.record) == _plain(got.record), fault
            assert ck.record["checkpoint"] == got.record["checkpoint"]
            info = ck.record["checkpoint"]
            assert info["restored"] == min(fault[2] // 16 * 16, 848)
            if fault[3] != "bitflip":
                assert info["compared"] == 0 and info["cut"] is None
            if info["cut"] is not None:
                cut += 1
                assert ck.status == "completed" and ck.cycles == 851
                assert fault[2] < info["cut"] <= fault[2] + 16 * EARLY_STOP
        assert batch.started == 1
    finally:
        batch.close()
    assert cut >= 5


def test_checkpoints_of_another_program_are_refused(form, tmp_path):
    ref, binary = form
    _, path = _golden_checkpoints(form, tmp_path)
    with pytest.raises(P.TestbenchError, match="exited with 2.*another program"):
        P.run(P.argv(ref, binary, SUM_HEX, max_cycles=7410, fault=("cpuregs[10]", 4, 300, "bitflip"),
                     checkpoints=str(path)), timeout=60)
    path.write_bytes(path.read_bytes()[:-5])
    with pytest.raises(P.TestbenchError, match="exited with 2.*truncated"):
        P.run(P.argv(ref, binary, str(SUM_ELF), fault=("cpuregs[10]", 4, 300, "bitflip"),
                     checkpoints=str(path), **ELF_OPTS), timeout=60)


# -- the controller ----------------------------------------------------------

ROWS = [(i + 1, cycle, target, bit) for i, (target, bit, cycle, model) in enumerate(FAULTS)
        if model == "bitflip" and target != "regfile_size" and cycle < 851]


def _install(form, tmp_path, monkeypatch, drop=()):
    """The checkout's manifest registered, without the keys in `drop`."""
    ref, _ = form
    if ref:
        data = dict(manifest())
        for k in drop:
            data.pop(k, None)
        install_package(tmp_path, monkeypatch, data)
    else:
        install_native(tmp_path, monkeypatch)
        reg = next((tmp_path / "hfim_home" / "simulators").rglob("manifest.yaml"))
        data = yaml.safe_load(reg.read_text())
        for k in drop:
            data.pop(k, None)
        reg.write_text(yaml.safe_dump(data))


def _rows(form, tmp_path, monkeypatch, drop=(), **over):
    _install(form, tmp_path, monkeypatch, drop)
    c = new_controller(rtl_config(tmp_path, rows=ROWS, **over))
    g, res = golden_dir_from(c, tmp_path)
    got = _replay(c, ROWS)
    used = c._ck_path
    c.cleanup()
    return got, used, g, res


def test_the_controller_rows_are_the_rows_from_reset(form, tmp_path, monkeypatch):
    on, used, g, res = _rows(form, tmp_path / "on", monkeypatch)
    assert used == str(g / CHECKPOINTS_FILE)
    record = res.trace["rtl"]["checkpoints"]
    assert record["file"] == CHECKPOINTS_FILE and record["bytes"] == (g / CHECKPOINTS_FILE).stat().st_size
    off, used, _, _ = _rows(form, tmp_path / "off", monkeypatch, rtl_checkpoints=False)
    assert used is None
    # A package of before 0.4.0: no checkpoints taken, none used.
    old, used, g_old, res_old = _rows(form, tmp_path / "old", monkeypatch, drop=("checkpoints",))
    assert used is None and res_old.trace["rtl"]["checkpoints"] is None
    assert not (g_old / CHECKPOINTS_FILE).exists()
    assert on == off == old


def test_a_checkpoint_file_that_is_not_the_goldens_is_not_used(form, tmp_path, monkeypatch):
    _install(form, tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path, rows=ROWS))
    g, _ = golden_dir_from(c, tmp_path)
    assert c._ck_path
    with open(g / CHECKPOINTS_FILE, "ab") as fh:
        fh.write(b"\0")
    c.set_golden_dir(str(g))
    assert c._ck_path is None
    (g / CHECKPOINTS_FILE).unlink()
    c.set_golden_dir(str(g))
    assert c._ck_path is None
    c.cleanup()


@pytest.mark.parametrize("value, ok", [(None, True), (True, True), (False, True), ("yes", False),
                                       (1, False)])
def test_rtl_checkpoints_must_be_a_boolean(tmp_path, value, ok):
    from fim.core import rtl_plan
    cfg = {"simulator_backend": "rtl", "target_types": ["register"], "target_registers": ["x5"],
           "rtl_checkpoints": value,
           "fault_model": "single_bit_flip", "simulator": "hfim-sim-rtl@0.4.0",
           "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}
    if ok:
        rtl_plan.check_config(cfg)
    else:
        with pytest.raises(rtl_plan.PlanRefused, match="rtl_checkpoints: .* must be true or false"):
            rtl_plan.check_config(cfg)


@pytest.fixture(params=["docker", "native"])
def installed(request, tmp_path, monkeypatch):
    if request.param == "docker":
        install_package(tmp_path, monkeypatch)
    else:
        install_native(tmp_path, monkeypatch)
    return request.param


def test_a_server_injection_job_starts_from_the_goldens_checkpoints(installed, tmp_path):
    """`run_golden` (the prepare step) leaves the checkpoints in the
    golden's directory; `run_campaign --inject-index` (one Injection Job)
    starts its row from them and records the row a whole campaign records."""
    rows = [(1, 347, "decoded_imm_j", 18), (2, 300, "cpuregs[14]", 4), (3, 300, "reg_next_pc", 31)]
    root, elf = _repo(tmp_path, faultlist_csv="campaigns/faults.csv", num_injections=len(rows))
    write_faultlist(root / "campaigns" / "faults.csv", rows)
    g = _run(root, "fim.scripts.run_golden", "sum", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    golden = [p.parent for p in (root / "golden").rglob("trace.json")]
    assert len(golden) == 1 and (golden[0] / CHECKPOINTS_FILE).is_file()
    whole = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml")
    assert whole.returncode == 0, whole.stdout[-3000:] + whole.stderr[-3000:]
    [out] = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    with open(out / "injections.csv", newline="") as f:
        want = list(csv.DictReader(f))
    for i, row in enumerate(want):
        job = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml", "--inject-index", str(i),
                   "--campaign-id", f"job{i}")
        assert job.returncode == 0, job.stdout[-3000:] + job.stderr[-3000:]
        evidence = json.loads(next((root / "results" / f"job{i}").rglob(
            f"injection_{i + 1:04d}.json")).read_text())
        assert evidence["observed"]["checkpoint"]["restored"] is not None
        if i == 0:
            assert evidence["observed"]["checkpoint"]["cut"] is not None
        with open(root / "results" / f"job{i}" / "injections" / f"{i + 1:04d}" / "injections.csv",
                  newline="") as f:
            [got] = list(csv.DictReader(f))
        for k in ("injection_id", "target_name", "bit_position", "instruction_count", "outcome",
                  "original_value", "faulty_value", "exit_code", "timed_out", "hang_cutoff",
                  "state_match", "sdc_details"):
            assert got[k] == row[k], (k, got, row)
    assert [r["outcome"] for r in want] == ["masked", "sdc", "crash"]
    shutil.rmtree(root / "results")
