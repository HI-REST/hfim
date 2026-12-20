# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a Server needs of the RTL backend, on the real testbench
(tests/rtl_support.py): container names that say which Server Job they are
of, no more testbenches per process than it may run whatever num_workers
says, and the docker image run by the id its tag had at setup."""
import json
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

import pytest
import yaml

from fim.core import rtl_protocol as P
from tests.rtl_support import (
    ROOT, SUM_ELF, golden_dir_from, image, install_native, install_package, manifest,
    new_controller, rtl_config, write_faultlist,
)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)
from tests.test_rtl_batch import ROWS, _replay
from tests.test_rtl_campaign import _repo, _run

# cpu_state bit 2 at cycle 492 never reaches fim_exit: with a budget of
# hang_icount_factor x 851 cycles it runs for as long as the test needs.
HANG = [(1, 492, "cpu_state", 2)]


def test_a_container_name_carries_the_server_job(monkeypatch):
    monkeypatch.delenv(P.JOB_ENV, raising=False)
    assert re.fullmatch(rf"hfim_rtl_{P.RUN_TOKEN}_\d+", P.container_name())
    monkeypatch.setenv(P.JOB_ENV, "sum_20261220_1-00000007")
    assert re.fullmatch(rf"hfim_rtl_{P.RUN_TOKEN}_sum_20261220_1-00000007_\d+",
                        P.container_name())
    # Only what a container name may hold.
    monkeypatch.setenv(P.JOB_ENV, "a b/c:d")
    assert re.fullmatch(rf"hfim_rtl_{P.RUN_TOKEN}_a_b_c_d_\d+", P.container_name())


def _job(root, *args, env=None):
    """run_campaign as a Server Job runs it, in the background."""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p), **(env or {}))
    return subprocess.Popen([sys.executable, "-m", "fim.scripts.run_campaign",
                             "campaigns/rtl.yaml", *args], cwd=str(root), env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _named(part):
    got = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}", "--filter",
                          f"name={part}"], capture_output=True, text=True)
    return got.stdout.split()


def _golden(root, elf):
    g = _run(root, "fim.scripts.run_golden", "sum", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]


def test_an_injection_job_names_its_container_after_the_job(tmp_path, monkeypatch):
    """`run_campaign --inject-index 0 --campaign-id CID`, the Server's
    Injection Job CID-00000000: its container carries that id, and an
    interrupt removes it."""
    install_package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, faultlist_csv="campaigns/faults.csv",
                      hang_icount_factor=10_000_000, timeout=600)
    write_faultlist(root / "campaigns" / "faults.csv", HANG)
    _golden(root, elf)
    cid = f"srv{uuid.uuid4().hex[:8]}"
    proc = _job(root, "--inject-index", "0", "--campaign-id", cid)
    try:
        names = []
        for _ in range(600):
            names = _named(f"{cid}-00000000")
            if names or proc.poll() is not None:
                break
            time.sleep(0.1)
        assert names, proc.stdout.read()[-3000:] if proc.poll() is not None else "no container"
        assert len(names) == 1 and re.fullmatch(rf"hfim_rtl_[0-9a-f]{{12}}_{cid}-00000000_\d+",
                                                names[0])
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    for _ in range(50):
        if not _named(cid):
            break
        time.sleep(0.1)
    assert _named(cid) == []


def test_a_server_job_runs_one_testbench_whatever_num_workers_says(tmp_path, monkeypatch):
    """A whole-campaign Job (--campaign-id, no index) on a worker of the
    Fleet (FIM_WORKER_INDEX), with num_workers 4: one container at a time,
    named after the Job, and every row."""
    install_package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, num_injections=40, num_workers=4)
    _golden(root, elf)
    cid = f"srv{uuid.uuid4().hex[:8]}"
    most, stop = [0], threading.Event()

    def watch():
        while not stop.is_set():
            most[0] = max(most[0], len(_named(cid)))
            time.sleep(0.02)
    t = threading.Thread(target=watch)
    t.start()
    try:
        proc = _job(root, "--campaign-id", cid, env={"FIM_WORKER_INDEX": "0"})
        out, _ = proc.communicate(timeout=600)
    finally:
        stop.set()
        t.join()
    assert proc.returncode == 0, out[-3000:]
    assert "num_workers 4, but 1 testbench(es) at a time" in out
    assert most[0] == 1
    rows = (root / "results" / cid / "injections.csv").read_text().splitlines()
    assert len(rows) == 41
    assert _named(cid) == []


@pytest.fixture(params=["docker", "native"])
def form(request, tmp_path, monkeypatch):
    if request.param == "docker":
        install_package(tmp_path, monkeypatch)
    else:
        install_native(tmp_path, monkeypatch)
    return request.param


def _most_live(c, rows):
    """The rows' evidence, and the most testbenches alive at once."""
    most, stop = [0], threading.Event()

    def watch():
        while not stop.is_set():
            with P._lock:
                n = sum(1 for p in P._live.values() if p.poll() is None)
            most[0] = max(most[0], n)
            time.sleep(0.005)
    t = threading.Thread(target=watch)
    t.start()
    try:
        got = _replay(c, rows)
    finally:
        stop.set()
        t.join()
    return got, most[0]


def test_the_machine_limits_testbenches_per_process(form, tmp_path, monkeypatch):
    """HFIM_RTL_MAX_TESTBENCHES=2 under num_workers 4: two testbenches, the
    same rows as one worker."""
    monkeypatch.delenv("FIM_WORKER_INDEX", raising=False)
    c1 = new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=1))
    golden_dir_from(c1, tmp_path)
    want = _replay(c1, ROWS)
    c1.cleanup()
    monkeypatch.setenv("HFIM_RTL_MAX_TESTBENCHES", "2")
    c = new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=4))
    assert c._workers == 2
    golden_dir_from(c, tmp_path)
    got, most = _most_live(c, ROWS)
    assert got == want
    assert 1 <= most <= 2 and len(c._batches) == 2
    c.cleanup()
    assert not P._live


def test_a_server_job_limit_is_one_testbench(form, tmp_path, monkeypatch):
    monkeypatch.setenv("FIM_WORKER_INDEX", "3")
    monkeypatch.setenv("HFIM_RTL_MAX_TESTBENCHES", "8")
    c = new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=64))
    assert c._workers == 1
    golden_dir_from(c, tmp_path)
    _, most = _most_live(c, ROWS)
    assert most == 1 and len(c._batches) == 1
    c.cleanup()


def test_a_bad_limit_is_refused(tmp_path, monkeypatch):
    from fim.core.rtl_simulator import RTLSetupError
    install_package(tmp_path, monkeypatch)
    for bad in ("0", "many"):
        monkeypatch.setenv("HFIM_RTL_MAX_TESTBENCHES", bad)
        with pytest.raises(RTLSetupError, match="HFIM_RTL_MAX_TESTBENCHES"):
            new_controller(rtl_config(tmp_path, num_workers=2))


def _build(tag, dockerfile):
    subprocess.run(["docker", "build", "-q", "-t", tag, "-"], input=dockerfile, text=True,
                   check=True, capture_output=True)
    return subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag],
                          capture_output=True, text=True, check=True).stdout.strip()


def test_the_image_runs_by_the_id_it_had_at_setup(tmp_path, monkeypatch):
    """The manifest names a tag; the tag moves to an image without the
    testbench while the campaign runs: every row still runs the image the
    campaign started with, and its id is recorded."""
    from fim.core.rtl_simulator import RTLSetupError
    base = image()
    binary = manifest()["runtime"]["docker"]["binary"]["riscv32"]
    tag = f"hfim_rtl_test_moving:{P.RUN_TOKEN}"
    ids = []
    try:
        ids.append(_build(tag, f"FROM {base}\nLABEL org.hfim.test=first\n"))
        data = yaml.safe_load(yaml.safe_dump(manifest()))
        data["runtime"]["docker"]["image"] = tag
        install_package(tmp_path, monkeypatch, data)
        c = new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=2))
        assert c._image == ids[0] and c._image.startswith("sha256:")
        assert c.identity["image"] == tag and c.identity["image_id"] == ids[0]
        golden, res = golden_dir_from(c, tmp_path)
        assert res.trace["rtl"]["image_id"] == ids[0]
        # The tag now names an image whose testbench is gone.
        ids.append(_build(tag, f"FROM {base}\nRUN rm {binary}\n"))
        assert ids[1] != ids[0]
        cmd = P.batch_argv(c._image, c._binary, str(SUM_ELF), max_cycles=10)
        assert ids[0] in cmd and tag not in cmd
        got = _replay(c, ROWS)
        assert all(not (e or "").startswith("infrastructure failure") for e, *_ in got), got
        c.cleanup()
        # A seeded draw records the image beside the target list it drew from.
        c.draw_faultlist(random.Random(1), 2, (63, 851))
        targets = json.loads((tmp_path / "out" / "rtl_targets.json").read_text())
        assert (targets["image"], targets["image_id"]) == (tag, ids[0])
        # A later setup in the same process (one campaign sets up more than
        # once) finds the tag moved: refused, never run on the other image.
        with pytest.raises(RTLSetupError, match="moved from"):
            new_controller(rtl_config(tmp_path, rows=ROWS, num_workers=2))
    finally:
        P.kill_live()
        subprocess.run(["docker", "rmi", "-f", tag, *ids], capture_output=True)
