# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Run a worker agent against the real Redis from FIM_REDIS_URL.

    python3 -m hfim_server.worker [--once]
    python3 -m hfim_server.worker --pool N         # run N workers, indices 0..N-1
    python3 -m hfim_server.worker --pool N --base B # indices B..B+N-1

FIM_WORKER_INDEX selects the per-worker consumer name and the per-injection
port/workdir overlay. --once processes a single job then exits (useful for
smoke tests); the default loops forever.

--pool runs N child workers under one process so a single systemd unit can
supervise a student's whole fleet. Each child gets a distinct
FIM_WORKER_INDEX (so the GDB/QMP/m5 ports and the m5out scratch dir never
collide, per worker_env_overlay). The parent reaps a dead child, kills the
process group of the job that child was running (QEMU/GDB/feeder would
otherwise keep running, holding the worker's ports), and respawns it with the
SAME index after a short backoff, so an inner crash never takes the fleet
down; systemd's Restart=always is the outer safety net. The respawned child
re-reads its own unacked job first, so the job is retried, not lost.
FIM_WORKER_COUNT is the default for N when --pool is given no number (the
systemd unit sets it).

When FIM_PERSIST=1 the worker attaches the ledger so record_finish lands in
SQLite straight from the worker (the queued path's terminal write); with it
off the ledger is a no-op and the worker just streams results to Redis.
"""
import os
import signal
import sys
import time

from hfim_server.api.db import Ledger
from hfim_server.worker.agent import (
    WorkerAgent,
    kill_recorded_job_group,
    redis_from_env,
)


def _run_one(idx: int, once: bool) -> int:
    os.environ["FIM_WORKER_INDEX"] = str(idx)
    # A previous incarnation of this index may have died mid-job; make sure
    # its job tree is gone before we re-run that job from our pending list.
    kill_recorded_job_group(idx)
    client = redis_from_env()
    ledger = Ledger.from_env()
    agent = WorkerAgent(client, worker_index=idx, ledger=ledger)
    if once:
        agent.run_once()
        return 0
    agent.run_forever(poll_sleep=0.1)
    return 0


def _arg_value(flag: str, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def _run_pool(count: int, base: int) -> int:  # pragma: no cover
    """Fork `count` workers (indices base..base+count-1) and keep them alive.

    One process owns the pool so a single systemd unit supervises a student's
    fleet. A dead child is respawned with its original index; the parent
    forwards SIGTERM/SIGINT to the children for a clean `systemctl stop`."""
    children: dict = {}  # pid -> index

    def _spawn(idx: int) -> None:
        pid = os.fork()
        if pid == 0:  # child
            os._exit(_run_one(idx, once=False))
        children[pid] = idx

    def _term(_signo, _frame):
        # Job trees live in their own sessions, so SIGTERM to the children
        # alone would orphan them; kill every recorded job group too.
        for idx in list(children.values()):
            kill_recorded_job_group(idx)
        for pid in list(children):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.time() + 5
        while children and time.time() < deadline:
            try:
                pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                break
            if pid:
                children.pop(pid, None)
            else:
                time.sleep(0.1)
        os._exit(0)

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    for k in range(count):
        _spawn(base + k)

    while True:
        try:
            pid, _status = os.waitpid(-1, 0)
        except ChildProcessError:
            return 0  # no children left
        idx = children.pop(pid, None)
        if idx is None:
            continue
        # The child ran its job in a separate session, so the job's process
        # tree did not die with it. Kill that group (recorded by the child)
        # before the replacement re-runs the job on the same ports.
        kill_recorded_job_group(idx)
        # Respawn the dead worker with its original index after a short backoff
        # so a tight crash loop does not spin the CPU.
        time.sleep(1.0)
        _spawn(idx)


def main() -> int:
    if "--pool" in sys.argv:
        count = int(_arg_value("--pool") or os.environ.get("FIM_WORKER_COUNT", "1"))
        base = int(_arg_value("--base") or os.environ.get("FIM_WORKER_BASE", "0"))
        return _run_pool(max(1, count), base)
    idx = int(os.environ.get("FIM_WORKER_INDEX", "0"))
    return _run_one(idx, once="--once" in sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
