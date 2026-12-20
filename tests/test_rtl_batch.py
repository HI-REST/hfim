# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One testbench per worker (the package's `batch: true`), on the real
testbench in both forms: in Docker (skipped without Docker or the image)
and natively (skipped without HFIM_SIM_RTL_NATIVE); tests/rtl_support.py.

A batch row must be the row a process of its own gives, a row that hangs or
kills its testbench must cost only that row, there are never more
testbenches than workers, and an interrupt leaves none behind.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_protocol as P
from tests.rtl_support import (
    ROOT, SUM_ELF, golden_dir_from, image, install_native, install_package, manifest,
    native_prefix, new_controller, rtl_config,
)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)

FIX = Path(__file__).parent / "fixtures" / "rtl"
SUM_HEX = str(FIX / "sum.hex")
# sum_riscv32.elf: fim_init at 0x64, `result` at 0x2e4; the golden ends at 851.
ELF_OPTS = dict(max_cycles=8510, init_addr=0x64, observe=[(0x2e4, 4), (0x1ff00, 256)])
KNOWN = [
    ("cpuregs[27]", 5, 300, "bitflip"),       # masked
    ("cpuregs[14]", 4, 300, "bitflip"),       # sdc
    ("cpuregs[12]", 1, 300, "bitflip"),       # timeout at the budget
    ("reg_next_pc", 31, 300, "bitflip"),      # crash: fetch outside the memory map
    ("mem_addr", 11, 621, "bitflip"),         # crash: trap
    ("cpu_state", 2, 492, "bitflip"),         # timeout
    ("cpuregs[14]", 4, 300, "stuck0"),
    ("cpuregs[14]", 4, 300, "stuck1"),
    ("count_cycle", 40, 500, "bitflip"),      # a 64-bit flop
    ("regfile_size", 1, 3, "bitflip"),        # a parameter: the write does not take
    ("cpuregs[14]", 4, 5000, "bitflip"),      # after the end: never lands
]
# sum.hex: t4 flipped before the end marker is stored, the program spins on
# its last jump with no cycle budget to stop it.
HANG = ("cpuregs[29]", 0, 731, "bitflip")


@pytest.fixture(params=["docker", "native"])
def form(request):
    if request.param == "docker":
        return image(), manifest()["runtime"]["docker"]["binary"]["riscv32"]
    return None, str(native_prefix() / "bin" / "hfim-rtl-picorv32")


# In the environment of every testbench this test process starts, directly
# or through an HFIM process it starts.
TEST_RUN = os.environ["HFIM_RTL_TEST_RUN"] = uuid.uuid4().hex


def _ours(pid: str) -> bool:
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            return f"HFIM_RTL_TEST_RUN={TEST_RUN}".encode() in fh.read().split(b"\0")
    except OSError:
        return False


def _count(form, token=None):
    """The testbench processes (native) or containers (docker) there are
    now: of this process's run token, or of `token`; native, the ones that
    carry this test process's TEST_RUN (other tests may run the same
    testbench at the time; an orphan keeps its environment)."""
    ref, binary = form
    if ref:
        got = subprocess.run(["docker", "ps", "-a", "-q", "--filter",
                              f"label={P.RUN_LABEL}={token or P.RUN_TOKEN}"],
                             capture_output=True, text=True)
    else:
        got = subprocess.run(["pgrep", "-f", f"^{binary} "], capture_output=True, text=True)
        return sum(_ours(pid) for pid in got.stdout.split())
    return len(got.stdout.split())


def _gone(form, token=None):
    """No testbench left, within the few seconds a kill takes."""
    for _ in range(50):
        if _count(form, token) == 0:
            return True
        time.sleep(0.1)
    return False


def test_a_batch_record_is_the_record_of_a_process_of_its_own(form):
    ref, binary = form
    batch = P.Batch(ref, binary, str(SUM_ELF), **ELF_OPTS)
    try:
        for fault in KNOWN:
            alone = P.run(P.argv(ref, binary, str(SUM_ELF), fault=fault, **ELF_OPTS), timeout=60)
            got = batch.run(fault, timeout=60)
            # json.loads keeps the order of the line: equal dumps, equal lines.
            assert json.dumps(got.record) == json.dumps(alone.record), fault
        statuses = {batch.run(f, timeout=60).status for f in KNOWN}
        assert statuses == {"completed", "timeout", "crash"}
        assert batch.started == 1
    finally:
        batch.close()
    assert _gone(form)


def test_a_bad_fault_line_is_an_error_and_the_batch_goes_on(form):
    ref, binary = form
    batch = P.Batch(ref, binary, SUM_HEX, max_cycles=7410)
    try:
        with pytest.raises(P.TestbenchError, match="refused the fault: no state element nope"):
            batch.run(("nope", 1, 3, "bitflip"), timeout=60)
        with pytest.raises(P.TestbenchError, match="bit 40 outside cpuregs"):
            batch.run(("cpuregs[10]", 40, 3, "bitflip"), timeout=60)
        r = batch.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60)
        assert (r.status, r.mmio_result) == ("completed", 0x8B)
        assert batch.started == 1
    finally:
        batch.close()


def test_a_hanging_fault_costs_only_its_row(form):
    ref, binary = form
    batch = P.Batch(ref, binary, SUM_HEX, max_cycles=10**12)
    try:
        assert batch.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60).mmio_result == 0x8B
        with pytest.raises(P.TestbenchError, match="wall-clock timeout after 2s"):
            batch.run(HANG, timeout=2)
        assert _gone(form) and not P._live
        # A new testbench for the rest of the batch.
        assert batch.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60).mmio_result == 0x8B
        assert batch.run(("reg_next_pc", 31, 300, "bitflip"), timeout=60).status == "crash"
        assert batch.started == 2 and _count(form) == 1
    finally:
        batch.close()
    assert _gone(form)


def test_a_testbench_that_dies_costs_only_its_row(form):
    ref, binary = form
    batch = P.Batch(ref, binary, SUM_HEX, max_cycles=10**12)
    try:
        batch.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60)

        def kill():
            time.sleep(1)
            if ref:
                subprocess.run(["docker", "kill", batch._name], capture_output=True)
            else:
                batch._proc.kill()
        threading.Thread(target=kill).start()
        with pytest.raises(P.TestbenchError, match="exited with"):
            batch.run(HANG, timeout=60)
        assert batch.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60).mmio_result == 0x8B
        assert batch.started == 2
    finally:
        batch.close()
    assert _gone(form)


def test_kill_live_leaves_no_testbench(form):
    ref, binary = form
    batches = [P.Batch(ref, binary, SUM_HEX, max_cycles=10**12) for _ in range(2)]
    for b in batches:
        b.run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60)
    assert _count(form) == 2
    P.kill_live()
    assert _gone(form)
    # A Batch whose testbench was killed starts a new one for its next fault.
    assert batches[0].run(("cpuregs[10]", 4, 300, "bitflip"), timeout=60).mmio_result == 0x8B
    for b in batches:
        b.close()
    assert _gone(form) and not P._live


# -- the controller ----------------------------------------------------------

# The bit flips of KNOWN on targets of the list, before the golden's end,
# twice: 14 rows.
ROWS = [(i + 1, cycle, target, bit) for i, (target, bit, cycle, _) in enumerate(
    [f for f in KNOWN if f[3] == "bitflip" and f[2] < 851 and f[0] != "regfile_size"] * 2)]


def _install(form, tmp_path, monkeypatch, data=None):
    ref, _ = form
    if ref:
        install_package(tmp_path, monkeypatch, data)
    else:
        install_native(tmp_path, monkeypatch)
        if data is not None:
            reg = next((tmp_path / "hfim_home" / "simulators").rglob("manifest.yaml"))
            native = yaml.safe_load(reg.read_text())
            native.pop("batch", None)
            reg.write_text(yaml.safe_dump(native))


def _replay(c, rows, timeout=60, budget=8510):
    """The campaign's replay loop (_start_replay, _replay_row): the rows'
    evidence, in order."""
    faults = [FaultSpec(i - 1, cycle, "register", target, bit) for i, cycle, target, bit in rows]
    c.set_golden_top(851)
    c.check_replay(faults)
    c.set_instruction_budget(budget)
    got = []
    for f in faults:
        c.prepare_injection(f)
        c.inject_register_fault(f.target_name, 1 << f.bit_position,
                                instruction_count=f.instruction_count)
        run = c.continue_and_wait(timeout=timeout)
        got.append((run.error_message, run.timed_out, run.crashed, run.exit_code,
                    json.dumps(run.stats["injection_report"]) if run.stats else None,
                    (run.stats or {}).get("rtl", {}).get("cycles")))
    return got


@pytest.mark.parametrize("workers", [1, 3])
def test_workers_keep_at_most_one_testbench_each(form, tmp_path, monkeypatch, workers):
    _install(form, tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=workers))
    golden_dir_from(c, tmp_path)
    assert c._batch
    most, stop = [0], threading.Event()

    def watch():
        while not stop.is_set():
            most[0] = max(most[0], _count(form))
            time.sleep(0.02)
    t = threading.Thread(target=watch)
    t.start()
    try:
        got = _replay(c, ROWS)
    finally:
        stop.set()
        t.join()
    assert 1 <= most[0] <= workers
    # One testbench per worker for the whole batch, not one per row.
    assert sum(b.started for b in c._batches) <= workers < len(ROWS)
    c.cleanup()
    assert _gone(form) and not P._live
    # The rows of a package without batch: (0.2.0), one process per row.
    data = dict(manifest())
    data.pop("batch")
    one = tmp_path / "one"
    one.mkdir()
    _install(form, one, monkeypatch, data)
    c1 = new_controller(rtl_config(one, rows=ROWS, num_workers=workers))
    golden_dir_from(c1, one)
    assert not c1._batch
    assert _replay(c1, ROWS) == got
    assert c1._batches == []
    c1.cleanup()


def test_a_hanging_row_costs_only_that_row(form, tmp_path, monkeypatch):
    _install(form, tmp_path, monkeypatch)
    rows = [(1, 300, "cpuregs[14]", 4), (2, 492, "cpu_state", 2), (3, 300, "reg_next_pc", 31),
            (4, 300, "cpuregs[27]", 5)]
    c = new_controller(rtl_config(tmp_path, rows=rows))
    golden_dir_from(c, tmp_path)
    # cpu_state bit 2 at 492 runs to any budget: 10**10 cycles is hours.
    got = _replay(c, rows, timeout=3, budget=10**10)
    assert got[1][0].startswith("infrastructure failure: RTL testbench: wall-clock timeout after 3s")
    assert got[0][0] is None and got[0][3] == 0                       # completed (sdc)
    assert "guest crash: bus error fetch" in got[2][0]
    assert got[3][0] is None and got[3][3] == 0                       # completed (masked)
    assert c._batches[0].started == 2
    c.cleanup()
    assert _gone(form)


SCRIPT = r"""
import json, sys
from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_protocol
from tests.rtl_support import new_controller
cfg = json.loads(sys.argv[1])
c = new_controller(cfg)
c.run_golden(cfg["elf_path"], timeout=60)
c.set_golden_top(851)
faults = [FaultSpec(0, 300, "register", "cpuregs[14]", 4), FaultSpec(1, 492, "register", "cpu_state", 2)]
c.check_replay(faults)
c.set_instruction_budget(10**10)
for f in faults:
    c.prepare_injection(f)
    c.inject_register_fault(f.target_name, 1 << f.bit_position, instruction_count=f.instruction_count)
    print("ROW", rtl_protocol.RUN_TOKEN, flush=True)
    c.continue_and_wait(timeout=600)
"""


@pytest.mark.parametrize("workers", [1, 2])
def test_an_interrupt_leaves_no_testbench(form, tmp_path, monkeypatch, workers):
    """Ctrl-C (SIGINT to HFIM alone, not to its testbench) in the middle of
    a row: the worker's testbench is gone when HFIM exits."""
    _install(form, tmp_path, monkeypatch)
    cfg = rtl_config(tmp_path, rows=((1, 300, "cpuregs[14]", 4), (2, 492, "cpu_state", 2)),
                     num_workers=workers)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    proc = subprocess.Popen([sys.executable, "-c", SCRIPT, json.dumps(cfg)], cwd=str(ROOT),
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = []
    try:
        while len(lines) < 2:
            line = proc.stdout.readline()
            assert line, proc.stderr.read()[-3000:]
            if line.startswith("ROW "):  # not a log line
                lines.append(line.split())
        token = lines[1][1]
        time.sleep(2)            # the second row is running
        assert _count(form, token) >= 1
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=60)
    finally:
        # A failed check must not leave the hanging row running.
        if proc.poll() is None:
            proc.kill()
            if lines:
                subprocess.run(f"docker ps -aq --filter label={P.RUN_LABEL}={lines[0][1]} "
                               f"| xargs -r docker rm -f", shell=True, capture_output=True)
    assert proc.returncode != 0
    assert _gone(form, token)
