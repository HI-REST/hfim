# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""FIM gateway FastAPI app.

POST /v1/campaigns          -> spawn run_campaign.py on a config PATH
GET  /v1/campaigns/{cid}/stream -> SSE of the runner's stdout, then done frame
POST /v1/campaigns/{cid}/cancel -> terminate the runner
GET  /healthz               -> liveness

The gateway does NOT generate campaign config: the caller builds the YAML
and hands us its path. We only own process lifecycle + streaming.

Streaming design note: the child's stdout is drained by a plain daemon
THREAD into an in-memory buffer guarded by a lock. The SSE generator polls
that buffer with asyncio.sleep. We deliberately avoid asyncio.Queue here:
a Queue is bound to the event loop it was created on, and under the FastAPI
TestClient (and any multi-loop deployment) the submit handler, the drain
task, and the stream handler can run on different loops -- a Queue shared
across them raises "got Future attached to a different loop". A lock-guarded
list has no loop affinity and behaves identically under TestClient and
uvicorn-on-uds.
"""
import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from hfim_server.api.db import Ledger
from hfim_server.api.snapshot import (
    faultlist_rowcount as _faultlist_rowcount,
    remove_campaign_inputs as _remove_campaign_inputs,
    resolve_input_path as _resolve_input_path,
    snapshot_inputs as _snapshot_inputs,
    sweep_campaign_dirs as _sweep_campaign_dirs,
)

log = logging.getLogger("hfim_server.api.server")


@asynccontextmanager
async def _lifespan(_app):
    stop = _start_sweeper()
    try:
        yield
    finally:
        if stop is not None:
            stop.set()


app = FastAPI(title="FIM gateway", version="1", lifespan=_lifespan)

# Server API v1, beside the /v1/campaigns shape that takes a config path.
from hfim_server.v1.api import router as _v1_router  # noqa: E402

app.include_router(_v1_router)

# SQLite ledger. FIM_PERSIST=0 (default) returns a disabled ledger whose
# every method is a no-op, so the gateway keeps no campaign state.
# Kept module-level (not a FastAPI dependency) so the drain thread can
# write the finish row without a request scope.
LEDGER: Ledger = Ledger.from_env()


def _use_queue() -> bool:
    """Queue toggle. FIM_USE_QUEUE=1 routes submit through Redis Streams;
    anything else keeps the inline-subprocess path. This is the off switch
    for the queue."""
    return os.environ.get("FIM_USE_QUEUE", "0") == "1"


def _use_parallel() -> bool:
    """Per-injection expansion toggle, DEFAULT ON. Expanding a campaign into N per-injection
    jobs is the distributed path; it is only ever taken when _use_queue() is
    also on AND _parallel_preconditions_met() passes, so a box with no worker
    fleet up still runs inline rather than hanging. Set FIM_PARALLEL=0 to force
    the single-job queue path instead (the expander off switch)."""
    return os.environ.get("FIM_PARALLEL", "1").strip().lower() not in (
        "0", "false", "no", "",
    )


# A consumer idle longer than this AND holding no job is treated as dead. idle
# alone is not liveness: a worker grinding one slow injection (QEMU injects
# routinely exceed 30s) does not XREADGROUP again until it finishes, so its idle
# climbs while it is alive -- judging it dead collapsed live campaigns to inline
# mid-flight. So a consumer with pending>0 (holding a claimed job) counts alive
# while its idle stays under the reclaim threshold (a running job heartbeats its
# entry well inside that). Past the threshold its jobs are up for XAUTOCLAIM, so
# it is dead: counting it alive forever let a crashed fleet with stuck pending
# entries pass the preflight and swallow new campaigns. Matches
# fim_server._consumer_alive so both front doors gate identically.
_WORKER_LIVE_IDLE_MS = 60000


def _consumer_alive(c: dict) -> bool:
    """Alive if polled recently (idle < _WORKER_LIVE_IDLE_MS), or holding a
    job (pending > 0) with idle still under the reclaim threshold."""
    from hfim_server.worker.agent import RECLAIM_IDLE_MS  # noqa: PLC0415

    pending = int(c.get("pending", c.get(b"pending", 0)) or 0)
    idle = int(c.get("idle", c.get(b"idle", 0)) or 0)
    if idle < _WORKER_LIVE_IDLE_MS:
        return True
    return pending > 0 and idle < RECLAIM_IDLE_MS


def _parallel_preconditions_met() -> tuple:
    """Preflight the distributed path's hard dependencies. Returns (ok, reason);
    reason names the first missing one, or "" when all pass. A failure means
    submit() must fall back to the inline subprocess instead of fanning out to
    a fleet that is not there (which would never close the count -> client
    hang). Mirrors fim_server._parallel_preconditions_met so the gateway and
    the TCP server gate identically: ledger enabled, Redis reachable, and at
    least one live worker in this user's namespaced consumer group."""
    if not LEDGER.enabled:
        return False, "ledger disabled (FIM_PERSIST!=1 or unwritable FIM_DB_PATH)"
    try:
        from hfim_server.worker.agent import GROUP, JOBS_STREAM  # noqa: PLC0415
        client = _queue_client()
        client.ping()
    except Exception as e:  # noqa: BLE001
        return False, f"redis unreachable ({e})"
    try:
        consumers = client.xinfo_consumers(JOBS_STREAM, GROUP)
    except Exception as e:  # noqa: BLE001
        return False, f"no worker fleet (consumer group absent: {e})"
    live = [c for c in consumers if _consumer_alive(c)]
    if not live:
        return False, f"no live worker (group has {len(consumers)} stale)"
    return True, ""


def _queue_client():
    """Build the Redis client the gateway uses to enqueue jobs and tail
    results. Imported lazily so the module imports clean without redis-py.
    Tests inject a fake by setting server.QUEUE directly."""
    if QUEUE is not None:
        return QUEUE
    from hfim_server.worker.agent import redis_from_env  # noqa: PLC0415

    return redis_from_env()


# Test/deploy seam: when set, _queue_client returns this instead of building
# a real client. Tests assign a fakeredis instance here.
QUEUE = None


@dataclass
class _Job:
    proc: subprocess.Popen
    lines: list = field(default_factory=list)  # captured stdout, in order
    done: bool = False
    rc: Optional[int] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    user: str = ""  # SO_PEERCRED-resolved owner; "" when persistence is off


# campaign_id -> job
JOBS: dict[str, _Job] = {}


class SubmitRequest(BaseModel):
    config_path: str
    # Optional env overlay (e.g. FIM_GEM5_BINARY=... for the gem5 backend).
    env: dict[str, str] = {}
    # Owner Unix name (no 'fim-' prefix) and planned injection count, both
    # for the ledger. Ignored when FIM_PERSIST=0. the submitter fills
    # these.
    user: str = ""
    submitted: int = 0
    # The -n the student gave explicitly, 0 when they did not. Only consulted
    # for a faultlist_csv replay, where the CSV row count is the natural size
    # and num_injections is just the default.
    max_injections: int = 0


def _runner_cmd(config_path: str, campaign_id: Optional[str] = None) -> list[str]:
    """Argv for the campaign runner. Module form keeps PYTHONPATH honest.
    campaign_id makes the inline run write results/<campaign_id>/, the id
    the client was handed; without it the runner mints its own timestamped
    dir and the client's download by id finds nothing."""
    py = os.environ.get("FIM_PYTHON", sys.executable)
    cmd = [py, "-m", "fim.scripts.run_campaign", config_path]
    if campaign_id:
        cmd += ["--campaign-id", campaign_id]
    return cmd


def _results_csv_from_lines(lines: list[str]) -> Optional[str]:
    """Scrape the runner's results CSV path from its stdout.

    run_campaign.py prints 'Results: <dir>/injections.csv' on success. We
    read that rather than guessing the timestamped run dir. Returns the
    path if the line is present and the file exists, else None.
    """
    for text in lines:
        marker = "Results:"
        idx = text.find(marker)
        if idx == -1:
            continue
        path = text[idx + len(marker):].strip()
        if path.endswith("injections.csv") and os.path.isfile(path):
            return path
    return None


def _persist_runs_from_csv(cid: str, csv_path: str) -> None:
    """Fill the per-injection runs table + outcome tally from injections.csv.

    The inline gateway path has no per-worker hook, so the ledger's runs
    table (and campaign outcomes_json/completed) would otherwise stay empty.
    The runner's injections.csv is the campaign's authoritative result,
    so we read it back rather than re-deriving anything.
    Best-effort: any failure here must not change the finish status, so the
    caller records the terminal status first.
    """
    import csv as _csv  # noqa: PLC0415

    from hfim_server.csv_fields import raise_injections_field_limit

    raise_injections_field_limit()
    tally: dict[str, int] = {}
    n = 0
    try:
        fh = open(csv_path, newline="")
    except OSError:
        return
    with fh:
        try:
            persisted = list(_csv.DictReader(fh))
        except _csv.Error:
            return
        for row in persisted:
            outcome = (row.get("outcome") or "unknown").strip()
            tally[outcome] = tally.get(outcome, 0) + 1
            n += 1

            def _int(key: str) -> Optional[int]:
                raw = (row.get(key) or "").strip()
                try:
                    return int(raw)
                except (TypeError, ValueError):
                    return None

            dur_s = (row.get("execution_time") or "").strip()
            try:
                duration_ms = int(round(float(dur_s) * 1000))
            except (TypeError, ValueError):
                duration_ms = None

            LEDGER.record_run(
                job_id=f"{cid}-{row.get('injection_id') or n}",
                campaign_id=cid,
                outcome=outcome,
                register=(row.get("target_name") or None),
                bit_position=_int("bit_position"),
                icount=_int("instruction_count"),
                duration_ms=duration_ms,
            )
    LEDGER.record_finish(cid, 0, outcomes=tally, completed=n)


def _drain(job: _Job, cid: str) -> None:
    """Daemon thread: pump child stdout into job.lines, then mark done.

    Runs in a plain thread -- no event loop, no loop-bound primitives.
    On exit it records the terminal campaign status in the ledger (no-op
    when persistence is off).
    """
    assert job.proc.stdout is not None
    for raw in job.proc.stdout:
        text = raw.rstrip("\n")
        with job.lock:
            job.lines.append(text)
    rc = job.proc.wait()
    with job.lock:
        job.rc = rc
        job.done = True
        lines = list(job.lines)
    # Record the terminal status first so a CSV read failure cannot leave the
    # campaign stuck at 'running'. The per-injection enrichment is best-effort.
    LEDGER.record_finish(cid, rc)
    if LEDGER.enabled and rc == 0:
        csv_path = _results_csv_from_lines(lines)
        if csv_path is not None:
            try:
                _persist_runs_from_csv(cid, csv_path)
            except Exception:  # noqa: BLE001
                pass
    # The runner has exited and an inline campaign has no queued jobs that
    # could be redelivered, so its frozen inputs can go.
    _remove_campaign_inputs(cid)


def _own_campaign_config(cid: str, config_path: str) -> str:
    """Per-campaign gateway-owned dir under $FIM_WORK_ROOT/campaigns/<cid>/
    holding the config copy and the frozen inputs. Returns the owned config.

    The client hands us a path to its own temp config and deletes it the
    moment the dispatch call returns, so every path (queued or inline) must
    run against a copy, never the client's file."""
    from hfim_server.worker.agent import default_work_root  # noqa: PLC0415

    campaign_dir = os.path.join(default_work_root(), "campaigns", cid)
    os.makedirs(campaign_dir, exist_ok=True)
    return _snapshot_inputs(config_path, campaign_dir)


def _record_submit_if_enabled(cid: str, req: "SubmitRequest") -> None:
    """Insert the campaign row before any executor can record the finish."""
    if LEDGER.enabled and req.user:
        try:
            config_yaml = open(req.config_path, "r").read()
        except OSError:
            config_yaml = ""
        LEDGER.record_submit(cid, req.user, config_yaml, req.submitted)


def _caller(request: Request, user: str = "") -> tuple[str, bool]:
    """(Member, whether the Server administration asks). The Member is the
    Server Identity of the connection (v1/identity.py); a request that names
    another `user` finds nothing. Root on the socket itself, not a request
    the Public Endpoint passes on, is the administration and may name any."""
    from hfim_server.v1 import identity  # noqa: PLC0415
    member, entry = identity.member_and_entry(request.scope, request.headers)
    admin = identity.peer_uid(request.scope) == 0 and entry == "socket" \
        and identity.ENTRY_HEADER not in request.headers
    if user and user != member and not admin:
        raise HTTPException(status_code=404, detail="unknown campaign")
    return user or member, admin


@app.post("/v1/campaigns")
async def submit(req: SubmitRequest, request: Request):
    member, admin = _caller(request)
    req.user = (req.user or member) if admin else member
    if _draining():
        # `hfim server update` waits for Idle before a Release Switch, so no
        # Submission may start on one release and end on the next.
        return JSONResponse(status_code=503, content={
            "type": "about:blank", "status": 503, "code": "server_draining",
            "message": "the Server is being updated",
            "fix": "retry after the update"})
    if not os.path.isfile(req.config_path):
        raise HTTPException(status_code=400, detail="config_path not found")

    # Validate the config HERE, before any dispatch decision, so a bad campaign
    # is rejected as a single 400 the client can print -- not as N silently
    # failing worker jobs the student only sees as "[failed] N/N" with no
    # reason. Every path (parallel expand, queued, inline) loads this same
    # config; gating once up front means all three fail identically and early.
    from fim.utils.config import ConfigValidationError  # noqa: PLC0415

    from hfim_server.campaign_config import resolve_campaign  # noqa: PLC0415

    try:
        cfg = resolve_campaign(req.config_path)
    except ConfigValidationError as e:
        raise HTTPException(status_code=400, detail=f"config invalid: {e}")
    except Exception as e:  # malformed YAML, unreadable file, etc.
        raise HTTPException(status_code=400, detail=f"config error: {e}")

    cid = uuid.uuid4().hex[:12]

    # Any queued dispatch (single job OR per-injection expander) needs a live
    # worker fleet to actually run -- a job nobody consumes hangs the client.
    # So preflight ONCE: if the queue is wanted but the fleet is down, drop to
    # the inline subprocess for BOTH queued paths. This is what makes the
    # queue/expander toggles safe to leave on by default: no fleet -> inline,
    # never a stuck queued job.
    fleet_up = False
    if _use_queue():
        ok, reason = _parallel_preconditions_met()
        if ok:
            fleet_up = True
        else:
            log.info("queue path unavailable (%s); running inline", reason)
    want_parallel = fleet_up and _use_parallel()

    # A sampled campaign (`sampling:`) decides when to stop from the outcomes
    # of a contiguous prefix of its faultlist, which one runner process
    # sees and the per-injection fan-out does not. It runs as one job (its
    # own workers in parallel), never fanned out: fanning out the cap would
    # run every injection and defeat the stop.
    from hfim_server.campaign_config import is_sampled  # noqa: PLC0415
    if want_parallel and is_sampled(cfg):
        log.info("campaign has sampling:; running it as one job, not fanned out")
        want_parallel = False

    if want_parallel:
        from hfim_server.campaign_config import injection_count  # noqa: PLC0415

        count = injection_count(cfg)
        # A faultlist_csv replay runs every row of the CSV (core ignores
        # num_injections for it), so fanning out on num_injections -- usually
        # just the default 20 -- silently dropped or over-requested
        # rows. Fan out on the CSV's data-row count instead, unless the
        # student explicitly asked for fewer with -n.
        if cfg.get("faultlist_csv"):
            rows = _faultlist_rowcount(
                _resolve_input_path(str(cfg["faultlist_csv"])))
            if rows is not None:
                if 0 < req.max_injections < rows:
                    new_count = req.max_injections
                else:
                    new_count = rows
                log.info("faultlist_csv %s has %d rows; fanning out %d "
                         "injections (num_injections was %d)",
                         cfg["faultlist_csv"], rows, new_count, count)
                count = new_count
        # A campaign with no injection count cannot be fanned out: the expander
        # would enqueue 0 jobs and the gateway would report parallel=True for a
        # campaign that never completes. Drop to the inline path, which surfaces
        # the bad config honestly instead of a silent empty fan-out.
        if count <= 0:
            want_parallel = False

    if want_parallel:
        # Expand the campaign into N per-injection jobs and fan them
        # out onto the same stream. A fleet of workers each pulls one
        # injection. Deterministic in the campaign seed, so the parallel
        # outcome tally matches the single-process run for the same seed.
        import time  # noqa: PLC0415

        from hfim_server.api import expander  # noqa: PLC0415
        # Name the campaign id like the inline runner's result dir
        # (<bench>_<ts>; benchmark already carries the _<arch> suffix), so the
        # parallel output tree lands at <out>/<bench>_<arch>_<ts>/ -- the SAME
        # glob clients download results by; a bare uuid would name a dir
        # they cannot find. A short uuid tail keeps two campaigns
        # in the same second from colliding on the ledger key / output tree.
        _bench = str(cfg.get("benchmark") or "campaign")
        _ts = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1e6) % 1000000:06d}"
        cid = f"{_bench}_{_ts}_{uuid.uuid4().hex[:6]}"
        # The client hands us a path to its own temp config and deletes it
        # the moment the dispatch call returns. With N queued jobs that file
        # is still needed by workers that have not started yet, so copy it
        # (and freeze the ELF/golden/faultlist it points at) into a
        # gateway-owned per-campaign dir and expand against the copy.
        # The client's rm is then harmless.
        owned_config = await asyncio.to_thread(
            _own_campaign_config, cid, req.config_path)
        req.config_path = owned_config
        # Pre-create the shared per-campaign output tree ONCE, here in the
        # single gateway process, before any worker starts. Each worker only
        # makes its own leaf injections/<i>/ under an already-existing parent.
        # Without this the N workers race to mkdir(results/<cid>/injections,
        # parents=True) concurrently and one loses with EACCES on the half-
        # created parent, so its row is never recorded and the campaign never
        # completes. The gateway owning the shared dir removes that race.
        from hfim_server.campaign_config import output_root  # noqa: PLC0415
        out_root = output_root(cfg)
        shared_out = os.path.join(out_root, cid, "injections")
        os.makedirs(shared_out, exist_ok=True)
        jobs = expander.expand(
            cid, count, owned_config, env=req.env, user=req.user,
        )
        # submitted = N so the consolidator knows how many per-index rows to
        # expect before it marks the campaign finished.
        req.submitted = count
        _record_submit_if_enabled(cid, req)
        try:
            n = expander.enqueue_batch(_queue_client(), jobs)
        except expander.EnqueueError as e:
            # Some jobs may already be on the stream, so the client must NOT
            # rerun this campaign inline (it would run twice). Fail the ledger
            # row so nothing waits for jobs that were never enqueued, and hand
            # the cid back with failed=True.
            reason = (f"enqueue failed after {e.enqueued}/{count} jobs: "
                      f"{e.__cause__ or e}")
            log.error("campaign %s: %s", cid, reason)
            LEDGER.mark_failed(cid, reason)
            return JSONResponse(status_code=503, content={
                "campaign_id": cid, "failed": True, "detail": reason,
                "enqueued": e.enqueued,
            })
        return {"campaign_id": cid, "queued": True, "parallel": True,
                "expanded": n}

    if fleet_up:
        # Single-job queue path: enqueue and return instantly. The worker drains the
        # stream and shells out to the same runner. Execution is identical;
        # only the dispatch is asynchronous. Reached when the queue is on, a
        # worker is live, but the expander is off (FIM_PARALLEL=0).
        from hfim_server.worker.agent import WorkerAgent  # noqa: PLC0415

        # Same ownership as the parallel path: the queued job may start long
        # after the client has deleted its temp config.
        req.config_path = await asyncio.to_thread(
            _own_campaign_config, cid, req.config_path)
        _record_submit_if_enabled(cid, req)
        WorkerAgent.enqueue(
            _queue_client(), cid, req.config_path,
            env=req.env, user=req.user, submitted=req.submitted,
        )
        return {"campaign_id": cid, "queued": True}

    req.config_path = await asyncio.to_thread(
        _own_campaign_config, cid, req.config_path)
    env = os.environ.copy()
    env.update(req.env)
    env.setdefault("PYTHONUNBUFFERED", "1")
    proc = subprocess.Popen(
        _runner_cmd(req.config_path, cid),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
        cwd=env.get("FIM_ROOT", os.getcwd()),
    )
    job = _Job(proc=proc, user=req.user)
    JOBS[cid] = job
    # Record the submit BEFORE the drain thread can record the finish, so
    # the campaign row always exists when record_finish updates it.
    _record_submit_if_enabled(cid, req)
    threading.Thread(target=_drain, args=(job, cid), daemon=True).start()
    return {"campaign_id": cid}


@app.get("/v1/campaigns/{cid}/stream")
async def stream(cid: str, request: Request):
    job = JOBS.get(cid)
    member, admin = _caller(request)
    if not admin:
        owner = job.user if job is not None else member
        if LEDGER.enabled and job is None and LEDGER.get_campaign(cid, member) is None:
            owner = None
        if owner != member:
            raise HTTPException(status_code=404, detail="unknown campaign")
    if job is not None:
        return StreamingResponse(
            _stream_inproc(job), media_type="text/event-stream"
        )
    if _use_queue():
        # Queued path: the job ran (or is running) in a worker; tail the
        # shared results stream for this campaign id.
        return StreamingResponse(
            _stream_results(cid), media_type="text/event-stream"
        )
    raise HTTPException(status_code=404, detail="unknown campaign")


async def _stream_inproc(job: "_Job"):
    """SSE generator over an in-process job's stdout buffer (inline path)."""
    cursor = 0
    while True:
        with job.lock:
            new = job.lines[cursor:]
            cursor = len(job.lines)
            finished = job.done
            rc = job.rc
        for line in new:
            yield f"data: {json.dumps({'line': line})}\n\n"
        if finished and cursor >= len(job.lines):
            yield f"data: {json.dumps({'event': 'done', 'rc': rc})}\n\n"
            return
        await asyncio.sleep(0.02)


async def _stream_results(cid: str):
    """SSE generator that tails the Redis `results` stream for one campaign.

    Worker frames are {"line": ...} and one terminal {"event":"done","rc":N}.
    We re-emit exactly those so the wire format matches the in-process path
    byte-for-byte: a client cannot tell which executor produced the stream.
    """
    from hfim_server.worker.agent import RESULTS_STREAM, _b  # noqa: PLC0415

    client = _queue_client()
    last_id = "0"
    while True:
        msgs = client.xread({RESULTS_STREAM: last_id}, count=64, block=500)
        if not msgs:
            await asyncio.sleep(0.02)
            continue
        for _stream, entries in msgs:
            for msg_id, fields in entries:
                last_id = _b(msg_id)
                jid = _b(fields.get(b"job_id") or fields.get("job_id"))
                if jid != cid:
                    continue
                payload = json.loads(
                    _b(fields.get(b"result") or fields.get("result"))
                )
                yield f"data: {json.dumps(payload)}\n\n"
                if payload.get("event") == "done":
                    return


@app.post("/v1/campaigns/{cid}/cancel")
async def cancel(cid: str, request: Request, user: str = ""):
    job = JOBS.get(cid)
    user, admin = _caller(request, user)
    if job is None and LEDGER.enabled:
        # A Server API v1 Submission (`hfim server update --force` cancels
        # every id /healthz lists as active through this endpoint).
        from hfim_server.v1.api import ledger as v1_ledger  # noqa: PLC0415
        try:
            sub = v1_ledger().submission(cid)
        except Exception:  # noqa: BLE001
            sub = None
        if sub is not None and (admin or sub["member"] == user):
            from hfim_server.v1.jobs import cancel_submission  # noqa: PLC0415
            state = await asyncio.to_thread(
                cancel_submission, v1_ledger(), LEDGER, cid,
                "cancelled by the Server administration" if admin
                else "cancelled by the Member")
            return {"campaign_id": cid, "cancelled": True, "state": state}
        if admin:
            user = LEDGER.owner(cid) or user
    if job is None:
        # A queued campaign has no process here: mark it cancelling, so a
        # worker skips each of its Jobs that has not started.
        if LEDGER.enabled and user and LEDGER.mark_cancelling(cid, user):
            return {"campaign_id": cid, "cancelled": True, "queued": True}
        raise HTTPException(status_code=404, detail="unknown campaign")
    # When persistence is on, ownership is authoritative: a caller may only
    # cancel a campaign whose ledger row carries their user. mark_cancelling
    # returns False for a wrong/absent owner and we refuse with 403.
    if not admin and job.user != user:
        raise HTTPException(status_code=403, detail="not your campaign")
    if LEDGER.enabled and not LEDGER.mark_cancelling(cid, job.user):
        raise HTTPException(status_code=403, detail="not your campaign")
    if job.proc.poll() is None:
        job.proc.terminate()
    return {"campaign_id": cid, "cancelled": True}


@app.get("/v1/campaigns")
async def list_campaigns(request: Request, user: str = "", limit: int = 50):
    """User-scoped campaign list. Empty when persistence is off."""
    user, _ = _caller(request, user)
    return {"campaigns": LEDGER.list_campaigns(user, limit)}


@app.get("/v1/campaigns/{cid}/status")
async def campaign_status(cid: str, request: Request, user: str = ""):
    """User-scoped campaign status from the ledger. 404 for a wrong owner
    (indistinguishable from a missing id, so ownership cannot be probed)."""
    user, _ = _caller(request, user)
    row = LEDGER.get_campaign(cid, user)
    if row is None:
        raise HTTPException(status_code=404, detail="unknown campaign")
    return row


# How often the gateway re-runs the snapshot retention sweep (seconds).
_SWEEP_INTERVAL_S = 6 * 3600


def _sweep_loop(stop: threading.Event) -> None:
    """Retention sweep at startup, then every _SWEEP_INTERVAL_S. A thread,
    not an asyncio task: rmtree of a large golden copy would stall the event
    loop, and a thread keeps no loop affinity (see the module docstring)."""
    while True:
        try:
            _sweep_campaign_dirs(LEDGER)
        except Exception:  # noqa: BLE001
            log.exception("snapshot retention sweep failed")
        if stop.wait(_SWEEP_INTERVAL_S):
            return


def _start_sweeper() -> Optional[threading.Event]:
    """Start the retention sweep thread; returns the event that stops it.
    Only the ledger can prove a campaign is over, so with persistence off
    there is nothing the sweep may delete and no thread is started."""
    if not LEDGER.enabled:
        return None
    stop = threading.Event()
    threading.Thread(target=_sweep_loop, args=(stop,), daemon=True,
                     name="snapshot-sweep").start()
    from hfim_server.v1.api import ledger as v1_ledger  # noqa: PLC0415
    from hfim_server.v1.jobs import redeliver_forever  # noqa: PLC0415
    threading.Thread(target=redeliver_forever, args=(_queue_client, v1_ledger, stop),
                     daemon=True, name="v1-outbox").start()
    return stop


def _release() -> Optional[str]:
    """The Server Release this process runs. The docker Server Image carries
    FIM_RELEASE; a native release venv is /opt/hfim/releases/<id>/venv."""
    rel = os.environ.get("FIM_RELEASE", "").strip()
    if rel:
        return rel
    parts = os.path.realpath(sys.prefix).split(os.sep)
    if len(parts) >= 3 and parts[-1] == "venv" and parts[-3] == "releases":
        return parts[-2]
    return None


def _drain_marker() -> str:
    """/etc/hfim/drain/<account>: written by `hfim server update` while it
    waits for this account to be Idle before a Release Switch."""
    ns = os.environ.get("FIM_QUEUE_NS", "").strip() or "default"
    return os.path.join(os.environ.get("FIM_DRAIN_DIR", "/etc/hfim/drain"), ns)


def _draining() -> bool:
    return os.path.exists(_drain_marker())


def _queue_state() -> dict:
    """Live workers, queued and running Jobs of this account's queue."""
    from hfim_server.worker.agent import GROUP, JOBS_STREAM  # noqa: PLC0415

    state = {"workers_live": 0, "queued": 0, "running": 0}
    try:
        client = _queue_client()
        consumers = client.xinfo_consumers(JOBS_STREAM, GROUP)
        state["workers_live"] = len([c for c in consumers if _consumer_alive(c)])
        for g in client.xinfo_groups(JOBS_STREAM):
            name = g.get("name", g.get(b"name"))
            if (name.decode() if isinstance(name, bytes) else name) == GROUP:
                pending, lag = g.get("pending", g.get(b"pending")), g.get("lag", g.get(b"lag"))
                if pending is None or lag is None:
                    raise ValueError("Redis did not report the queue counts")
                state["running"], state["queued"] = int(pending), int(lag)
                break
        else:
            raise ValueError("Redis did not report the account's consumer group")
    except Exception as e:  # noqa: BLE001
        state["queue_error"] = str(e)[:200]
    return state


@app.get("/healthz")
async def healthz():
    """Liveness plus what `hfim server install|update` reads: the Server
    Release, the versions, live workers, queued and running Jobs, the drain
    state, and the Submissions that are not terminal."""
    import fim  # noqa: PLC0415
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415

    try:
        server_version = version("hfim-server")
    except PackageNotFoundError:
        server_version = None
    active, unfetched = [], []
    ledger_error = None
    try:
        active = list(LEDGER.active_campaigns())
        if LEDGER.enabled:
            from hfim_server.v1.api import ledger as v1_ledger  # noqa: PLC0415
            ledger = v1_ledger()
            active += ledger.active()
            unfetched = ledger.unfetched()
    except Exception as exc:  # noqa: BLE001
        ledger_error = type(exc).__name__
    out = {"ok": True, "release": _release(),
           "versions": {"core": fim.__version__, "server": server_version},
           "draining": _draining(), "unfetched": unfetched, "active": active}
    if ledger_error is not None:
        out["ledger_error"] = ledger_error
    out.update(await asyncio.to_thread(_queue_state))
    return out
