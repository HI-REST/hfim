# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Jobs of a Server API v1 Submission, as a worker runs them.

    prepare   one per Submission: for each campaign, `hfim prepare --json`
              in the Run Tree (AS plans and acts: build, Golden,
              Checkpoint), then the campaign's Injection Jobs are released
              under its Concurrency Cap. A `golden` Submission (hfim golden
              --on) ends there; a `build` one (hfim build --on) prepares
              with --build-only and ends there too
    inject    one injection: `run_campaign --inject-index I --campaign-id
              CID --golden-key K` in the Run Tree; the Job that closes the
              campaign's count consolidates it (the existing fan-in)
    campaign  a whole campaign in one Job, for a backend that has no
              --inject-index path (gem5)

Every Job runs with HFIM_WORKSPACE (Builds and Goldens shared by Record
Key), HFIM_CAMPAIGN_MACHINE (the Neutral Provenance entries) and the
Forwarded Environment of the Submission. A cancelled Submission starts no
Job, and a running one is killed with its process group.
"""
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from hfim_server.v1 import identity
from hfim_server.v1.ledger import TERMINAL, V1Ledger
from hfim_server.v1.store import Store

log = logging.getLogger("hfim_server.v1.jobs")

LOG_TAIL = 12


# -- enqueue (the Gateway and the workers) ---------------------------------------

def server_release() -> Optional[str]:
    """The Server Release this process runs, as the Gateway reports it in
    /v1/info: FIM_RELEASE in the docker form, the release directory of the
    venv (/opt/hfim/releases/<id>/venv) in the native form."""
    rel = os.environ.get("FIM_RELEASE", "").strip()
    if rel:
        return rel
    parts = os.path.realpath(sys.prefix).split(os.sep)
    if len(parts) >= 3 and parts[-1] == "venv" and parts[-3] == "releases":
        return parts[-2]
    return None


def enqueue(client, job: Dict) -> None:
    from hfim_server.jobsig import sign  # noqa: PLC0415
    from hfim_server.worker.agent import JOBS_STREAM  # noqa: PLC0415
    client.xadd(JOBS_STREAM, {"job": json.dumps(sign(job))})


def prepare_job(sid: str, member: str) -> Dict:
    return {"v1": "prepare", "submission_id": sid, "campaign_id": sid, "user": member}


def deliver(client, ledger: V1Ledger, sid: Optional[str] = None, older_than_s: float = 0.0,
            ids: Optional[List[int]] = None) -> int:
    """Send the Jobs of the Ledger's outbox; how many went out. A Job Redis
    does not take stays in the outbox, and the Gateway sends it later
    (redeliver_forever), so a failure here loses nothing."""
    n = 0
    for row_id, job in ledger.outbox(sid, older_than_s, ids):
        try:
            enqueue(client, job)
        except Exception as exc:  # noqa: BLE001
            log.warning("Job %s of %s not sent yet: %s", job.get("job_id") or job.get("v1"),
                        job.get("submission_id"), exc)
            return n
        ledger.outbox_sent(row_id)
        n += 1
    return n


# A Job younger than this is still in the hands of the process that wrote it.
OUTBOX_AGE_S = 15.0


def redeliver_forever(client_of: Callable, ledger_of: Callable, stop: threading.Event) -> None:
    """The Gateway's thread: at start and then every OUTBOX_AGE_S, send the
    Jobs that a process which died, or a Redis which failed, left unsent."""
    while True:
        try:
            n = deliver(client_of(), ledger_of(), older_than_s=OUTBOX_AGE_S)
            if n:
                log.warning("sent %d Job(s) that were left unsent", n)
        except Exception:  # noqa: BLE001
            log.exception("sending the unsent Jobs failed")
        if stop.wait(OUTBOX_AGE_S):
            return


def release(client, ledger: V1Ledger, sid: str) -> int:
    """Enqueue the Injection Jobs the Concurrency Cap allows now."""
    ids = ledger.release(sid)
    if ids:
        deliver(client, ledger, sid, ids=ids)
    return len(ids)


# -- context of one Submission --------------------------------------------------------

class Context:
    def __init__(self, ledger: V1Ledger, store: Store, sid: str):
        self.ledger, self.store, self.sid = ledger, store, sid
        self.sub = ledger.submission(sid)
        self.body = json.loads(self.sub["body_json"])
        self.run = store.run_tree(self.sub["workspace"], sid)
        self.log_path = store.log_path(sid)
        self.legacy = None          # the worker's campaign ledger, when it has one

    def env(self) -> Dict[str, str]:
        machine = {"machine": identity.server_name(), "submission_id": self.sid,
                   "snapshot_identity": self.body.get("snapshot"),
                   "core_identity": identity.core_identity(),
                   "transport": self.sub["transport"]}
        # The Server Release the Jobs run on, so a fetched provenance.json
        # names it (a core that does not know the entry drops it).
        release = server_release()
        if release:
            machine["server_release"] = release
        env = {str(k): str(v) for k, v in (self.body.get("forwarded_env") or {}).items()}
        env.update({"HFIM_WORKSPACE": str(self.store.workspace(self.sub["workspace"])),
                    "HFIM_CAMPAIGN_MACHINE": json.dumps(machine, sort_keys=True),
                    "FIM_ROOT": str(self.run), "PYTHONUNBUFFERED": "1"})
        return env

    def cancelled(self) -> bool:
        return self.ledger.is_cancelled(self.sid)

    def log_line(self, line: str, event: bool = True) -> None:
        # The Submission log is a copy; a full User Base must not stop the
        # Ledger from recording why the Submission failed (scenario 16).
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            log.warning("Submission log of %s not written: %s", self.sid, exc)
        if event:
            self.ledger.event(self.sid, "log", {"line": line})

    def state(self, state: str, campaign_id: Optional[str] = None, **extra) -> None:
        data = {"state": state}
        if campaign_id:
            data["campaign_id"] = campaign_id
        data.update(extra)
        self.ledger.event(self.sid, "state", data)


def settle_legacy(legacy, sid_campaigns, member: str) -> None:
    """The fan-in rows of the campaign ledger (hfim_server.api.db) of an
    ended Submission: none stays active, so /healthz and a Drain see the
    account idle."""
    if legacy is None or not getattr(legacy, "enabled", False):
        return
    for c in sid_campaigns:
        status = (legacy.campaign_progress(c["campaign_id"]) or {}).get("status")
        if status not in ("queued", "running", "cancelling"):
            continue
        if c["state"] == "cancelled":
            legacy.mark_cancelling(c["campaign_id"], member)
            legacy.mark_cancelled(c["campaign_id"])
        elif c["state"] == "failed":
            legacy.mark_failed(c["campaign_id"], c.get("reason") or "failed")


def cancel_submission(ledger: V1Ledger, legacy, sid: str,
                      reason: str = "cancelled by the Member") -> str:
    """Cancel a Submission; its state after that. Workers see the state
    before any Job starts (the start check is one transaction with this
    cancel) and kill the ones that run."""
    state, changed = ledger.cancel(sid, reason)
    if changed:
        try:
            settle_legacy(legacy, ledger.campaigns(sid), ledger.submission(sid)["member"])
        except Exception:  # noqa: BLE001
            log.exception("settling the campaigns of %s failed", sid)
    return state


def maybe_finish(ctx: Context) -> None:
    end = ctx.ledger.finish_submission(ctx.sid)
    if end is None:
        if ctx.cancelled():
            settle_legacy(ctx.legacy, ctx.ledger.campaigns(ctx.sid), ctx.sub["member"])
        return
    settle_legacy(ctx.legacy, ctx.ledger.campaigns(ctx.sid), ctx.sub["member"])
    ctx.log_line(f"{ctx.sid}: {end['state']}", event=False)
    try:
        from hfim_server.v1.notify import submission_ended  # noqa: PLC0415
        submission_ended(ctx.ledger, ctx.sub["member"], ctx.sid, end)
    except Exception:  # noqa: BLE001
        log.exception("notifying the end of %s failed", ctx.sid)


def fail_campaign(ctx: Context, cid: str, code: int, reason: str) -> None:
    if ctx.ledger.finish_campaign(cid, "failed", code, reason):
        ctx.state("failed", cid, exit_code=code, reason=reason)


# -- a child process with its lines, killed on cancel ----------------------------------

def run_streamed(argv: List[str], env: Dict[str, str], cwd: Path,
                 on_line: Callable[[str], None], cancelled: Callable[[], bool]):
    """(exit code, stdout). stderr lines go to on_line as they come; a
    cancel kills the process group within a second."""
    full = dict(os.environ)
    full.update(env)
    proc = subprocess.Popen(argv, cwd=str(cwd), env=full, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1,
                            start_new_session=True)
    out: List[str] = []
    t = threading.Thread(target=lambda: out.append(proc.stdout.read()), daemon=True)
    t.start()
    killed = threading.Event()

    def watch():
        while proc.poll() is None:
            try:
                stop = cancelled()
            except Exception:  # noqa: BLE001
                stop = False
            if stop:
                killed.set()
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                return
            time.sleep(1.0)
    threading.Thread(target=watch, daemon=True).start()
    for raw in proc.stderr:
        on_line(raw.rstrip("\n"))
    rc = proc.wait()
    t.join(timeout=10)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    return (130 if killed.is_set() else rc), "".join(out)


# -- the Jobs ----------------------------------------------------------------------------

def process(agent, msg_id, job: Dict, redelivered: bool = False) -> None:
    from hfim_server.worker.agent import (  # noqa: PLC0415
        GROUP, JOBS_STREAM, HeartbeatUnavailable)
    # The delivery is renewed for the whole handler, from the Ledger open
    # through Preparation, the run and the fan-in, so no other worker
    # reclaims a Job that is still alive and runs it a second time.
    try:
        with agent.heartbeat(msg_id):
            # Opened before the acknowledging block: a worker that cannot
            # open the Ledger has recorded nothing, so the delivery stays
            # pending.
            ledger, store = V1Ledger.from_env(), Store()
            try:
                _process(agent, ledger, store, job, redelivered, _exhausted(
                    agent, msg_id) if redelivered else None)
            except Exception:  # noqa: BLE001
                # The Ledger or Redis did not take the result (a busy or full
                # disk): not acknowledged, so the Job comes back, at most
                # FIM_MAX_DELIVERIES times.
                log.exception("v1 job %s could not be recorded; it is left pending",
                              job.get("job_id") or job.get("submission_id"))
                return
            agent.r.xack(JOBS_STREAM, GROUP, msg_id)
    except HeartbeatUnavailable as exc:
        # Nothing ran and nothing is recorded; the delivery stays pending
        # and is reclaimed later (see WorkerAgent.heartbeat).
        log.warning("no heartbeat for job %s (%s); it is left pending, not run",
                    msg_id.decode() if isinstance(msg_id, bytes) else msg_id, exc)


def _exhausted(agent, msg_id) -> Optional[str]:
    """Why a Job is not run again: it was delivered too often without an
    outcome (it kills its worker), as for the campaigns of agent.py."""
    from hfim_server.worker.agent import MAX_DELIVERIES  # noqa: PLC0415
    times = agent._times_delivered(msg_id)
    if times is None or times <= MAX_DELIVERIES:
        return None
    return (f"job delivered {times} times without completing "
            f"(FIM_MAX_DELIVERIES={MAX_DELIVERIES})")


def _transient(exc: BaseException) -> bool:
    """A failure of the Ledger or of Redis, not of the Job."""
    from redis.exceptions import RedisError  # noqa: PLC0415
    return isinstance(exc, (sqlite3.OperationalError, RedisError))


def _process(agent, ledger: V1Ledger, store: Store, job: Dict, redelivered: bool,
             exhausted: Optional[str] = None) -> None:
    sid = job.get("submission_id", "")
    if ledger.submission(sid) is None:
        log.error("job for unknown Submission %s dropped", sid)
        return
    ctx = Context(ledger, store, sid)
    ctx.legacy = agent.ledger
    kind = job.get("v1")
    try:
        if kind == "prepare":
            prepare(agent, ctx, redelivered, exhausted)
        elif kind == "inject":
            inject(agent, ctx, job, redelivered, exhausted)
        elif kind == "campaign":
            whole_campaign(agent, ctx, job, redelivered, exhausted)
        else:
            log.error("unknown v1 job kind %r", kind)
    except Exception as exc:  # noqa: BLE001
        if _transient(exc) and exhausted is None:
            raise
        log.exception("v1 job %s of %s failed", kind, sid)
        cid = job.get("campaign_id")
        targets = [c["campaign_id"] for c in ledger.campaigns(sid)
                   if c["state"] not in TERMINAL] if kind == "prepare" else [cid]
        for c in targets:
            fail_campaign(ctx, c, 1, f"infrastructure failure: {exc!r}")
        maybe_finish(ctx)


def _flags(options: Dict) -> List[str]:
    out = []
    if options.get("no_build"):
        out.append("--no-build")
    if options.get("no_golden"):
        out.append("--no-golden")
    if options.get("allow_stale"):
        out.append("--allow-stale")
    return out


def prepare(agent, ctx: Context, redelivered: bool = False,
            exhausted: Optional[str] = None) -> None:
    """Each campaign in order. A campaign whose Preparation fails fails
    alone; the others still run."""
    options = ctx.body.get("options") or {}
    command = ctx.body.get("command", "run")
    camps = ctx.ledger.campaigns(ctx.sid)
    if not redelivered and any(c["state"] != "staged" for c in camps):
        return          # a second copy of this Job, or a cancelled Submission
    if exhausted:
        # The campaign being prepared kills the worker; before any started,
        # nothing tells which one does.
        guilty = [c for c in camps if c["state"] == "preparing"] \
            or [c for c in camps if c["state"] == "staged"]
        for c in guilty:
            fail_campaign(ctx, c["campaign_id"], 1, f"infrastructure failure: {exhausted}")
        camps = ctx.ledger.campaigns(ctx.sid)
    for camp in camps:
        cid = camp["campaign_id"]
        if ctx.cancelled():
            break
        # `preparing`: a worker died during this campaign's Preparation and
        # the Job came back; it is prepared again (hfim prepare is idempotent).
        if camp["state"] not in ("staged", "preparing"):
            continue
        if not ctx.ledger.job_start(f"{cid}-prepare", ctx.sid, cid, "prepare", None,
                                    redelivered):
            break
        if not ctx.ledger.advance_campaign(cid, state="preparing"):
            break
        ctx.state("preparing", cid)
        tail: List[str] = []

        def line(text, tail=tail):
            tail.append(text)
            del tail[:-LOG_TAIL]
            ctx.log_line(text)
        argv = [sys.executable, "-m", "fim.cli", "prepare", str(ctx.run / camp["config_path"]),
                "--json", *_flags(options)]
        if command == "build":
            argv.append("--build-only")
        rc, out = run_streamed(argv, ctx.env(), ctx.run, line, ctx.cancelled)
        ctx.ledger.job_end(f"{cid}-prepare", "ok" if rc == 0 else f"exit {rc}")
        if ctx.cancelled():
            break
        report = {}
        for text in reversed(out.strip().splitlines()):
            try:
                report = json.loads(text)
                break
            except ValueError:
                continue
        if rc != 0 or not report.get("ok"):
            reason = "\n".join(tail[-6:]) or report.get("error") or f"exit {rc}"
            fail_campaign(ctx, cid, rc or 1, f"the Preparation failed: {reason}")
            continue
        harts = int(report.get("harts") or 1)
        cap = identity.concurrency_cap(harts)
        injections = int(report.get("injections") or 0)
        keys = report.get("keys") or {}
        if command != "run":
            # The Build (and the Golden) stay in the Workspace by Record Key;
            # nothing is injected and no campaign directory is written.
            if command == "build":
                keys = {"build": keys.get("build")}
            ctx.ledger.set_campaign(cid, keys_json=json.dumps(keys), injections=0,
                                    harts=harts, cap=cap)
            ctx.log_line(f"{cid}: {command} done, " + ", ".join(
                f"{k} {v}" for k, v in keys.items() if v))
            if ctx.ledger.finish_campaign(cid, "succeeded", 0):
                ctx.state("succeeded", cid, exit_code=0, golden_key=keys.get("golden"))
            continue
        whole = camp["job_shape"] == "campaign"
        if injections and not whole:
            # The fan-in counter of the existing consolidation, and the shared
            # output tree made once before any Injection Job starts. Both come
            # before `running`: a worker that dies here prepares it again.
            cfg_text = (ctx.run / camp["config_path"]).read_text()
            if agent.ledger is not None:
                agent.ledger.record_submit(cid, ctx.sub["member"], cfg_text, injections)
            (ctx.run / camp["output_dir"] / cid / "injections").mkdir(parents=True,
                                                                      exist_ok=True)
        if not ctx.ledger.advance_campaign(
                cid, {"v1": "campaign", "submission_id": ctx.sid, "campaign_id": cid,
                      "user": ctx.sub["member"]} if whole else None,
                state="running", keys_json=json.dumps(keys), injections=injections,
                harts=harts, cap=cap):
            break
        ctx.state("running", cid, golden_key=keys.get("golden"))
        ctx.log_line(f"{cid}: {injections} injections, at most {cap} at a time "
                     f"({harts} harts per injection), Golden {keys.get('golden')}")
        _start(agent, ctx, cid)
    if redelivered:
        # The worker that died may have left a campaign `running` with no Job.
        for camp in ctx.ledger.campaigns(ctx.sid):
            if camp["state"] == "running":
                _start(agent, ctx, camp["campaign_id"])
    maybe_finish(ctx)


def _start(agent, ctx: Context, cid: str) -> None:
    """The Jobs of a campaign that is `running`. Doing it again adds none."""
    camp = ctx.ledger.campaign(cid)
    if camp["job_shape"] == "campaign":
        deliver(agent.r, ctx.ledger, ctx.sid)
    elif camp["injections"] == 0:
        if ctx.ledger.finish_campaign(cid, "succeeded", 0):
            ctx.state("succeeded", cid, exit_code=0)
    else:
        release(agent.r, ctx.ledger, ctx.sid)


def _legacy_job(ctx: Context, camp: Dict, idx: Optional[int]) -> Dict:
    keys = json.loads(camp["keys_json"] or "{}")
    extra = ["--golden-key", keys["golden"]] if keys.get("golden") else []
    job = {"campaign_id": camp["campaign_id"], "config_path": str(ctx.run / camp["config_path"]),
           "env": ctx.env(), "user": ctx.sub["member"],
           "out_dir": str(ctx.run / camp["output_dir"] / camp["campaign_id"])}
    if idx is None:
        extra = ["--campaign-id", camp["campaign_id"]] + extra
    else:
        job["injection_index"] = idx
        job["job_id"] = f"{camp['campaign_id']}-{idx:08d}"
    job["extra_args"] = extra
    return job


def _recorded(agent, ctx: Context, camp: Dict, job_id: str) -> None:
    """A Job came back whose run the campaign ledger holds: its worker died
    before it finished the bookkeeping. Do the rest of it, each part once."""
    cid = camp["campaign_id"]
    ctx.ledger.injection_done(cid, agent.ledger.run_outcome(job_id), job_id)
    # Only the Job that closed the count consolidates.
    if agent.ledger.closing_job(cid) == job_id:
        status = agent.ledger.campaign_progress(cid)["status"]
        if status in ("done", "failed"):
            rc, info = (0 if status == "done" else 1), {}
        else:
            rc, info = agent._finalize_parallel_campaign(_legacy_job(ctx, camp, None), cid, None)
            agent._remove_inputs(cid)
        state = "succeeded" if rc == 0 else "failed"
        if ctx.ledger.finish_campaign(cid, state, rc, None if rc == 0 else
                                      "no injection of the campaign has a result"):
            ctx.state(state, cid, exit_code=rc, **(info or {}))
    release(agent.r, ctx.ledger, ctx.sid)
    maybe_finish(ctx)


def inject(agent, ctx: Context, job: Dict, redelivered: bool = False,
           exhausted: Optional[str] = None) -> None:
    from hfim_server.worker.agent import _read_single_row  # noqa: PLC0415
    cid, idx = job["campaign_id"], int(job["injection_index"])
    camp = ctx.ledger.campaign(cid)
    job_id = f"{cid}-{idx:08d}"
    recorded = redelivered and agent.ledger is not None and agent.ledger.has_run(job_id)
    if camp is None or camp["state"] != "running":
        if recorded:        # the campaign ended without this one in its count
            ctx.ledger.injection_done(cid, agent.ledger.run_outcome(job_id), job_id)
        if redelivered:
            maybe_finish(ctx)
        return
    if recorded:
        return _recorded(agent, ctx, camp, job_id)      # never run or counted twice
    if not ctx.ledger.job_start(job_id, ctx.sid, cid, "inject", idx, redelivered):
        return
    legacy = _legacy_job(ctx, camp, idx)
    lines: List[str] = []

    def line(text):
        lines.append(text)
        del lines[:-LOG_TAIL]
        ctx.log_line(f"[{cid} #{idx + 1}] {text}", event=False)
    if exhausted:
        line(f"infrastructure failure: {exhausted}")
        rc, agent._last_results_csv = 1, None
    else:
        rc = agent._run_job(legacy, None, on_line=line, cancelled=ctx.cancelled)
    if ctx.cancelled():
        ctx.ledger.job_end(job_id, "cancelled")
        maybe_finish(ctx)
        return
    csv_path = agent._last_results_csv
    row = _read_single_row(csv_path) if csv_path else None
    outcome = (row.get("outcome") if row else None) or (
        "error" if rc and not exhausted else "infrastructure_failure")
    last, final_rc, info = (False, rc, None)
    if agent.ledger is not None:
        try:
            last, final_rc, info = agent._finish_parallel_job(legacy, cid, rc, exhausted)
        except sqlite3.IntegrityError:
            return      # another delivery of this Job recorded it meanwhile
    camp, _ = ctx.ledger.injection_done(cid, outcome, job_id)
    ctx.log_line(f"{cid}: injection {idx + 1}/{camp['injections']}: {outcome}")
    ctx.ledger.event(ctx.sid, "progress", {
        "campaign_id": cid, "completed": camp["completed"], "total": camp["injections"],
        "outcomes": json.loads(camp["outcomes_json"] or "{}")})
    if last:
        state = "succeeded" if final_rc == 0 else "failed"
        reason = None if final_rc == 0 else "\n".join(lines[-6:])
        if ctx.ledger.finish_campaign(cid, state, final_rc, reason):
            ctx.state(state, cid, exit_code=final_rc, **(info or {}))
    release(agent.r, ctx.ledger, ctx.sid)
    maybe_finish(ctx)


def whole_campaign(agent, ctx: Context, job: Dict, redelivered: bool = False,
                   exhausted: Optional[str] = None) -> None:
    cid = job["campaign_id"]
    camp = ctx.ledger.campaign(cid)
    if camp is None or camp["state"] != "running":
        if redelivered:
            maybe_finish(ctx)
        return
    if exhausted:
        fail_campaign(ctx, cid, 1, f"infrastructure failure: {exhausted}")
        maybe_finish(ctx)
        return
    if not ctx.ledger.job_start(f"{cid}-campaign", ctx.sid, cid, "campaign", None,
                                redelivered):
        return
    legacy = _legacy_job(ctx, camp, None)
    ctx.log_line(f"{cid}: one Campaign Job (this backend has no per-injection path): "
                 + " ".join(legacy["extra_args"]))
    tail: List[str] = []

    def line(text):
        tail.append(text)
        del tail[:-LOG_TAIL]
        ctx.log_line(text)
    rc = agent._run_job(legacy, None, on_line=line, cancelled=ctx.cancelled)
    ctx.ledger.job_end(f"{cid}-campaign", f"exit {rc}")
    if ctx.cancelled():
        return
    state = "succeeded" if rc == 0 else "failed"
    if ctx.ledger.finish_campaign(cid, state, rc, None if rc == 0 else "\n".join(tail[-6:])):
        ctx.state(state, cid, exit_code=rc)
    maybe_finish(ctx)
