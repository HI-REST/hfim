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
              --inject-index path (gem5, OVP, hardware) or a campaign with
              `sampling:`

Every Job runs with HFIM_WORKSPACE (Builds and Goldens shared by Record
Key), HFIM_CAMPAIGN_MACHINE (the Neutral Provenance entries) and the
Forwarded Environment of the Submission. A cancelled Submission starts no
Job, and a running one's process group gets SIGTERM, then SIGKILL after a
grace period. A Job is acknowledged once the Ledger holds its outcome; a
redelivered one reconciles what its dead worker recorded instead of
running again.
"""
import json
import logging
import os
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
# Seconds between SIGTERM and SIGKILL when a cancel stops a Job's process
# group.
CANCEL_GRACE_S = 5.0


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


def release(client, ledger: V1Ledger, sid: str) -> int:
    """Enqueue the Injection Jobs the Concurrency Cap allows now."""
    pairs = ledger.release(sid)
    sub = ledger.submission(sid)
    for cid, idx in pairs:
        enqueue(client, {"v1": "inject", "submission_id": sid, "campaign_id": cid,
                         "injection_index": idx, "job_id": f"{cid}-{idx:08d}",
                         "user": sub["member"] if sub else ""})
    return len(pairs)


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
        # HFIM_STATION_WAIT: a Job whose hardware station another Job holds
        # waits for it, instead of failing because the two were queued at
        # once.
        env.update({"HFIM_WORKSPACE": str(self.store.workspace(self.sub["workspace"])),
                    "HFIM_CAMPAIGN_MACHINE": json.dumps(machine, sort_keys=True),
                    "HFIM_STATION_WAIT": "1",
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


def maybe_finish(ctx: Context) -> None:
    end = ctx.ledger.finish_submission(ctx.sid)
    if end is None:
        if ctx.cancelled():
            settle_legacy(ctx.legacy, ctx.ledger.campaigns(ctx.sid), ctx.sub["member"])
        return
    settle_legacy(ctx.legacy, ctx.ledger.campaigns(ctx.sid), ctx.sub["member"])
    ctx.log_line(f"{ctx.sid}: {end['state']}", event=False)
    ctx.ledger.event(ctx.sid, "end", end)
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
    cancel stops the process group within a second: SIGTERM, then SIGKILL
    after a grace period, so the child can stop what it started."""
    from hfim_server.worker.agent import kill_process_group  # noqa: PLC0415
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
                kill_process_group(proc.pid, grace_s=CANCEL_GRACE_S)
                return
            time.sleep(1.0)
    threading.Thread(target=watch, daemon=True).start()
    for raw in proc.stderr:
        on_line(raw.rstrip("\n"))
    rc = proc.wait()
    t.join(timeout=10)
    # Whatever the child left in its group goes too.
    kill_process_group(proc.pid, grace_s=CANCEL_GRACE_S)
    return (130 if killed.is_set() else rc), "".join(out)


# -- the Jobs ----------------------------------------------------------------------------

def process(agent, msg_id, job: Dict, redelivered: bool = False) -> None:
    from hfim_server.worker.agent import GROUP, JOBS_STREAM  # noqa: PLC0415
    try:
        # The delivery is renewed for the whole handler: Preparation, the
        # run and the fan-in, so no other worker reclaims a Job that is
        # still alive and runs it a second time.
        with agent.heartbeat(msg_id):
            _process(agent, job, redelivered)
    except Exception:  # noqa: BLE001
        # The outcome is not in the Ledger (it could not be written): the
        # delivery stays pending, is redelivered and reconciled then.
        log.exception("v1 job %s of %s not recorded; left pending",
                      job.get("v1"), job.get("submission_id"))
        return
    # Acknowledged last, once the Ledger holds the outcome.
    agent.r.xack(JOBS_STREAM, GROUP, msg_id)


def _process(agent, job: Dict, redelivered: bool) -> None:
    ledger, store = V1Ledger.from_env(), Store()
    sid = job.get("submission_id", "")
    if ledger.submission(sid) is None:
        log.error("job for unknown Submission %s dropped", sid)
        return
    ctx = Context(ledger, store, sid)
    ctx.legacy = agent.ledger
    kind = job.get("v1")
    try:
        if kind == "prepare":
            prepare(agent, ctx)
        elif kind == "inject":
            inject(agent, ctx, job, redelivered)
        elif kind == "campaign":
            whole_campaign(agent, ctx, job)
        else:
            log.error("unknown v1 job kind %r", kind)
    except Exception as exc:  # noqa: BLE001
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


def prepare(agent, ctx: Context) -> None:
    """Each campaign in order. A campaign whose Preparation fails fails
    alone; the others still run."""
    options = ctx.body.get("options") or {}
    command = ctx.body.get("command", "run")
    for camp in ctx.ledger.campaigns(ctx.sid):
        cid = camp["campaign_id"]
        if ctx.cancelled():
            break
        # `preparing`: a worker died during this campaign's Preparation and
        # the Job came back; it is prepared again (hfim prepare is idempotent).
        if camp["state"] not in ("staged", "preparing"):
            continue
        if not ctx.ledger.job_start(f"{cid}-prepare", ctx.sid, cid, "prepare", None):
            break
        ctx.ledger.set_campaign(cid, state="preparing")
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
        ctx.ledger.set_campaign(cid, state="running", keys_json=json.dumps(keys),
                                injections=injections, harts=harts, cap=cap)
        ctx.state("running", cid, golden_key=keys.get("golden"))
        ctx.log_line(f"{cid}: {injections} injections, at most {cap} at a time "
                     f"({harts} harts per injection), Golden {keys.get('golden')}")
        if camp["job_shape"] == "campaign":
            enqueue(agent.r, {"v1": "campaign", "submission_id": ctx.sid, "campaign_id": cid,
                              "user": ctx.sub["member"]})
            continue
        if injections == 0:
            if ctx.ledger.finish_campaign(cid, "succeeded", 0):
                ctx.state("succeeded", cid, exit_code=0)
            continue
        # The fan-in counter of the existing consolidation, and the shared
        # output tree made once before any Injection Job starts.
        cfg_text = (ctx.run / camp["config_path"]).read_text()
        if agent.ledger is not None:
            agent.ledger.record_submit(cid, ctx.sub["member"], cfg_text, injections)
        (ctx.run / camp["output_dir"] / cid / "injections").mkdir(parents=True, exist_ok=True)
        release(agent.r, ctx.ledger, ctx.sid)
    maybe_finish(ctx)


def _legacy_job(ctx: Context, camp: Dict, idx: Optional[int]) -> Dict:
    keys = json.loads(camp["keys_json"] or "{}")
    extra = ["--golden-key", keys["golden"]] if keys.get("golden") else []
    job = {"campaign_id": camp["campaign_id"], "config_path": str(ctx.run / camp["config_path"]),
           "env": ctx.env(), "user": ctx.sub["member"]}
    if idx is None:
        extra = ["--campaign-id", camp["campaign_id"]] + extra
    else:
        job["injection_index"] = idx
        job["job_id"] = f"{camp['campaign_id']}-{idx:08d}"
    job["extra_args"] = extra
    return job


def inject(agent, ctx: Context, job: Dict, redelivered: bool = False) -> None:
    from hfim_server.worker.agent import _read_single_row  # noqa: PLC0415
    cid, idx = job["campaign_id"], int(job["injection_index"])
    camp = ctx.ledger.campaign(cid)
    job_id = f"{cid}-{idx:08d}"
    if camp is None or camp["state"] != "running":
        return
    if redelivered and agent.ledger is not None and agent.ledger.has_run(job_id):
        # A worker died after recording the run: never run or counted
        # twice, but finish what it left undone.
        _reconcile_injection(agent, ctx, camp, idx, job_id)
        return
    if not ctx.ledger.job_start(job_id, ctx.sid, cid, "inject", idx):
        return
    legacy = _legacy_job(ctx, camp, idx)
    lines: List[str] = []

    def line(text):
        lines.append(text)
        del lines[:-LOG_TAIL]
        ctx.log_line(f"[{cid} #{idx + 1}] {text}", event=False)
    rc = agent._run_job(legacy, None, on_line=line, cancelled=ctx.cancelled)
    if ctx.cancelled():
        ctx.ledger.job_end(job_id, "cancelled")
        maybe_finish(ctx)
        return
    csv_path = agent._last_results_csv
    row = _read_single_row(csv_path) if csv_path else None
    outcome = (row.get("outcome") if row else None) or ("error" if rc else "infrastructure_failure")
    last, final_rc, info = (False, rc, None)
    if agent.ledger is not None:
        last, final_rc, info = agent._finish_parallel_job(legacy, cid, rc)
    counted = ctx.ledger.injection_done(cid, outcome, job_id=job_id)
    if counted is not None:
        _progress(ctx, counted, idx, outcome)
    if last:
        state = "succeeded" if final_rc == 0 else "failed"
        reason = None if final_rc == 0 else "\n".join(lines[-6:])
        if ctx.ledger.finish_campaign(cid, state, final_rc, reason):
            ctx.state(state, cid, exit_code=final_rc, **(info or {}))
    release(agent.r, ctx.ledger, ctx.sid)
    maybe_finish(ctx)


def _record_campaign_rows(ctx: Context, camp: Dict) -> None:
    """The progress of a Campaign Job from the injections.csv it wrote: its
    rows are what ran (a sampled campaign stops before its cap)."""
    import csv  # noqa: PLC0415
    cid = camp["campaign_id"]
    path = ctx.run / camp["output_dir"] / cid / "injections.csv"
    outcomes: Dict[str, int] = {}
    try:
        with open(path, newline="") as fh:
            for row in csv.DictReader(fh):
                outcome = (row.get("outcome") or "").strip() or "unknown"
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
    except OSError:
        return          # no rows written: the failure reason says why
    completed = sum(outcomes.values())
    ctx.ledger.set_campaign(cid, completed=completed, outcomes_json=json.dumps(outcomes))
    ctx.ledger.event(ctx.sid, "progress", {
        "campaign_id": cid, "completed": completed, "total": camp["injections"],
        "outcomes": outcomes})


def _progress(ctx: Context, camp: Dict, idx: int, outcome: str) -> None:
    cid = camp["campaign_id"]
    ctx.log_line(f"{cid}: injection {idx + 1}/{camp['injections']}: {outcome}")
    ctx.ledger.event(ctx.sid, "progress", {
        "campaign_id": cid, "completed": camp["completed"], "total": camp["injections"],
        "outcomes": json.loads(camp["outcomes_json"] or "{}")})


def _reconcile_injection(agent, ctx: Context, camp: Dict, idx: int, job_id: str) -> None:
    """The redelivery of an Injection Job whose run row the campaign ledger
    already holds: count it in the v1 progress unless it was counted, close
    the campaign the fan-in closed (consolidating it if the dead worker had
    not), then release and finish as the original Job would have."""
    cid = camp["campaign_id"]
    job = ctx.ledger.job(job_id)
    if job is None or job.get("ended_at") is None:
        outcome = agent.ledger.run_outcome(job_id) or "infrastructure_failure"
        counted = ctx.ledger.injection_done(cid, outcome, job_id=job_id)
        if counted is not None:
            _progress(ctx, counted, idx, outcome)
    agent._finalize_if_stalled(_legacy_job(ctx, camp, idx), cid)
    status = (agent.ledger.campaign_progress(cid) or {}).get("status")
    if status in ("done", "failed"):
        state, rc = ("succeeded", 0) if status == "done" else ("failed", 1)
        if ctx.ledger.finish_campaign(cid, state, rc):
            ctx.state(state, cid, exit_code=rc)
    release(agent.r, ctx.ledger, ctx.sid)
    maybe_finish(ctx)


def whole_campaign(agent, ctx: Context, job: Dict) -> None:
    cid = job["campaign_id"]
    camp = ctx.ledger.campaign(cid)
    if camp is None or camp["state"] != "running":
        return
    ended = ctx.ledger.job(f"{cid}-campaign") or {}
    if ended.get("ended_at") is not None and str(ended.get("outcome")).startswith("exit "):
        # A redelivery after the run ended: the campaign is finished from
        # the recorded exit code, never run a second time.
        rc = int(str(ended["outcome"])[5:])
        state = "succeeded" if rc == 0 else "failed"
        if ctx.ledger.finish_campaign(cid, state, rc):
            ctx.state(state, cid, exit_code=rc)
        maybe_finish(ctx)
        return
    if not ctx.ledger.job_start(f"{cid}-campaign", ctx.sid, cid, "campaign", None):
        return
    legacy = _legacy_job(ctx, camp, None)
    ctx.log_line(f"{cid}: one Campaign Job (no per-injection path for this backend, "
                 "or a sampled campaign): " + " ".join(legacy["extra_args"]))
    tail: List[str] = []

    def line(text):
        tail.append(text)
        del tail[:-LOG_TAIL]
        ctx.log_line(text)
    rc = agent._run_job(legacy, None, on_line=line, cancelled=ctx.cancelled)
    ctx.ledger.job_end(f"{cid}-campaign", f"exit {rc}")
    if ctx.cancelled():
        return
    _record_campaign_rows(ctx, camp)
    state = "succeeded" if rc == 0 else "failed"
    if ctx.ledger.finish_campaign(cid, state, rc, None if rc == 0 else "\n".join(tail[-6:])):
        ctx.state(state, cid, exit_code=rc)
    maybe_finish(ctx)
