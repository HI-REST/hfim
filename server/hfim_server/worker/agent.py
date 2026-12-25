# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Redis Streams worker agent.

Pull loop. A job is either a whole campaign or, on the parallel path, one
injection of an expanded campaign.

  campaign_jobs  (stream)  -- gateway XADDs one message per campaign
       |
       v   XREADGROUP, consumer group "fim-workers"
   WorkerAgent.run_once()  -- shells out to run_campaign.py
       |
       v   XADD per stdout line + a terminal frame
   results        (stream) -- gateway tails this to feed its SSE endpoint
       |
       v   XACK once the outcome is durably recorded; on a crash the message
           stays pending. A respawned worker re-reads its OWN pending entries
           first (id "0"), and every worker periodically XAUTOCLAIMs entries
           idle longer than FIM_RECLAIM_IDLE_MS, so a job held by a dead
           consumer is picked up again instead of hanging the campaign.

Delivery is at-least-once. The ledger write (record_finish) is idempotent
on campaign_id, so a redelivered job that already finished does not corrupt
counters -- it just re-stamps the same terminal status. For per-injection
jobs the runs.job_id primary key is the dedup: a redelivered job whose run
row already exists is not re-run and never counted twice.

While a job runs, the worker heartbeats its pending entry (XCLAIM to itself,
JUSTID) so a long but healthy injection never looks idle enough to reclaim.

Testability: the agent takes an injected redis client. Tests pass a
fakeredis.FakeStrictRedis so the whole pull/run/ack cycle runs with no
server. Production builds the client from FIM_REDIS_URL.

decode_responses=False is assumed (bytes keys/values) to match the
appendix-D sketch and real redis-py defaults; we decode explicitly.
"""
import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator, Optional

log = logging.getLogger("hfim_server.worker.agent")

# Stream/group names are namespaced by FIM_QUEUE_NS so each deployment gets a
# PRIVATE consumer group. On a shared host every user's worker would otherwise
# join the one global "fim-workers" group and steal each other's jobs; a foreign
# worker with FIM_PERSIST off then runs injections, XACKs them, but records
# nothing in the ledger, so completed undercounts and the campaign hangs. Namespacing
# the group keeps fleets from different users from sharing one job pool.
#
# Resolved at import: the launcher sets FIM_QUEUE_NS before starting the server
# AND the workers, so both sides agree. Unset preserves the original names so
# existing single-tenant deployments and tests are byte-for-byte unchanged.
def queue_names(ns: str) -> tuple:
    """(jobs stream, results stream, consumer group) for namespace ns. The
    per-student redis ACL (hfim_server.redis_acl) grants access to exactly
    these keys, so both derive them from here."""
    suffix = f":{ns}" if ns else ""
    return (f"campaign_jobs{suffix}", f"results{suffix}",
            f"fim-workers{suffix}")


_QUEUE_NS = os.environ.get("FIM_QUEUE_NS", "").strip()
JOBS_STREAM, RESULTS_STREAM, GROUP = queue_names(_QUEUE_NS)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class HeartbeatUnavailable(Exception):
    """The thread that renews a delivery could not be started."""


# A pending entry idle longer than this is presumed abandoned by a dead
# consumer and is XAUTOCLAIMed by a live one. Running jobs heartbeat their
# entry every _HEARTBEAT_S, so this only has to comfortably exceed the
# heartbeat interval; 30 min also covers workers that predate the heartbeat.
RECLAIM_IDLE_MS = _env_int("FIM_RECLAIM_IDLE_MS", 30 * 60 * 1000)
# How often a worker scans for abandoned entries (seconds).
RECLAIM_INTERVAL_S = _env_int("FIM_RECLAIM_INTERVAL_S", 60)
# A job redelivered more than this many times is treated as poison: it is
# recorded as an infrastructure failure and acked instead of run again.
MAX_DELIVERIES = _env_int("FIM_MAX_DELIVERIES", 5)
# Hard wall-clock cap on one job (the whole runner process tree). Generous:
# core enforces the real per-injection timeout; this only catches a runner
# that wedged outside core's own timeout handling.
JOB_TIMEOUT_S = _env_int("FIM_JOB_TIMEOUT_S", 3600)
_HEARTBEAT_S = _env_int("FIM_HEARTBEAT_S", 60)
# Approximate cap on the results stream. Every stdout line of every job lands
# there and nothing else trims it, so without a cap it grows forever.
RESULTS_MAXLEN = _env_int("FIM_RESULTS_MAXLEN", 100000)


def default_work_root() -> str:
    """Where gateway-owned per-campaign config copies and per-worker scratch
    dirs live when FIM_WORK_ROOT is unset. Deployments set FIM_WORK_ROOT
    explicitly (the fleet units do), so this default only matters for dev
    and tests -- and it MUST be writable without privilege. A system path
    such as /var/fim/work is not writable by an unprivileged user, so makedirs
    on it would crash the gateway's expand path; a per-tempdir path always is."""
    return os.environ.get(
        "FIM_WORK_ROOT", os.path.join(tempfile.gettempdir(), "fim-work")
    )

# Per-worker port/scratch bases. A worker runs ONE simulation at a
# time, so a single offset per worker index is collision-free across the
# fleet -- no per-job port pool needed.
GDB_PORT_BASE = 20000
QMP_PORT_BASE = 30000
M5_PORT_BASE = 40000


def worker_env_overlay(worker_index: int) -> dict:
    """Per-worker env so N workers on one host never collide on the GDB/QMP/
    m5 ports or the gem5 m5out scratch dir. Deterministic in worker_index."""
    work_root = default_work_root()
    return {
        "FIM_WORKER_INDEX": str(worker_index),
        "FIM_GDB_PORT": str(GDB_PORT_BASE + worker_index),
        "FIM_QMP_PORT": str(QMP_PORT_BASE + worker_index),
        "FIM_M5_PORT": str(M5_PORT_BASE + worker_index),
        "FIM_WORKDIR": os.path.join(work_root, f"worker-{worker_index}"),
    }


# Where the deploy scripts put the shared redis password (0640, group
# fim-users). Used when neither FIM_REDIS_PASSWORD nor FIM_REDIS_PASSWORD_FILE
# is set and no per-student file exists, so a unit whose env file predates
# auth (or predates per-student ACLs) still authenticates.
DEFAULT_REDIS_PASSWORD_FILE = "/etc/hfim/redis.pass"
# Per-student redis credentials: /etc/hfim/<ns>.redis (owner fim-<ns>, 0600)
# holds the password of the redis ACL user fim-<ns>, which can only reach
# that student's own streams. add-user.sh creates both.
DEFAULT_REDIS_ACL_DIR = "/etc/hfim"


def per_user_password_file(ns: Optional[str] = None) -> Optional[str]:
    """Path of the per-student redis password file for namespace ns (default
    FIM_QUEUE_NS), or None when there is no namespace."""
    if ns is None:
        ns = os.environ.get("FIM_QUEUE_NS", "").strip()
    if not ns:
        return None
    acl_dir = os.environ.get("FIM_REDIS_ACL_DIR", "").strip() or DEFAULT_REDIS_ACL_DIR
    return os.path.join(acl_dir, f"{ns}.redis")


def _read_secret(path: str) -> Optional[str]:
    with open(path) as fh:
        return fh.read().strip() or None


def redis_credentials_from_env() -> tuple:
    """(username, password) for the redis connection. Either may be None.

    Password, in order: FIM_REDIS_PASSWORD; the file named by
    FIM_REDIS_PASSWORD_FILE; the per-student file /etc/hfim/<ns>.redis when it
    is readable; DEFAULT_REDIS_PASSWORD_FILE when readable. None means connect
    without AUTH (dev boxes, a URL that embeds it).

    Username: FIM_REDIS_USERNAME when set. Otherwise fim-<ns> when the
    password came from the per-student file, since that password belongs to
    that ACL user and not to the default one. With the shared file there is
    no username, so an un-migrated deployment authenticates as before."""
    username = os.environ.get("FIM_REDIS_USERNAME", "").strip() or None
    pw = os.environ.get("FIM_REDIS_PASSWORD", "").strip()
    if pw:
        return username, pw
    ns = os.environ.get("FIM_QUEUE_NS", "").strip()
    per_user = per_user_password_file(ns)
    path = os.environ.get("FIM_REDIS_PASSWORD_FILE", "").strip()
    if path:
        # An env file naming the per-student file but no username still
        # means that student's ACL user.
        if username is None and per_user and (
                os.path.abspath(path) == os.path.abspath(per_user)):
            username = f"fim-{ns}"
        try:
            return username, _read_secret(path)
        except OSError as exc:
            log.warning("cannot read FIM_REDIS_PASSWORD_FILE %s: %s", path, exc)
            return username, None
    if per_user:
        try:
            pw = _read_secret(per_user)
        except OSError:
            pw = None
        if pw:
            return username or f"fim-{ns}", pw
    try:
        return username, _read_secret(DEFAULT_REDIS_PASSWORD_FILE)
    except OSError:
        return username, None


def redis_password_from_env() -> Optional[str]:
    """The redis password alone; see redis_credentials_from_env()."""
    return redis_credentials_from_env()[1]


def redis_from_env():
    """Build a redis client from FIM_REDIS_URL plus the credentials from
    redis_credentials_from_env(). Imported lazily so the module imports clean
    on a box without redis-py installed. Every redis client in hfim_server is
    built here, so auth is configured in exactly one place.

    socket_timeout MUST stay None: the worker's XREADGROUP uses a server-side
    BLOCK (5s), and a non-None client socket_timeout shorter than that BLOCK
    makes every idle read raise redis TimeoutError. We pass it explicitly so a
    URL-embedded socket_timeout cannot reintroduce that failure."""
    import redis  # noqa: PLC0415

    url = os.environ.get("FIM_REDIS_URL", "redis://127.0.0.1:6379")
    kwargs = {"socket_timeout": None}
    username, pw = redis_credentials_from_env()
    if pw:
        kwargs["password"] = pw
        if username:
            kwargs["username"] = username
    return redis.Redis.from_url(url, **kwargs)


def publish_result(client, fields: dict) -> None:
    """XADD one frame to the results stream, approximately capped at
    RESULTS_MAXLEN so the stream cannot grow without bound."""
    if RESULTS_MAXLEN > 0:
        client.xadd(RESULTS_STREAM, fields, maxlen=RESULTS_MAXLEN,
                    approximate=True)
    else:
        client.xadd(RESULTS_STREAM, fields)


def pgid_file(worker_index: int) -> str:
    """Where a worker records the process group of the job it is running, so
    the --pool parent can kill that tree if the worker itself dies."""
    return os.path.join(default_work_root(), f"worker-{worker_index}",
                        "job.pgid")


def _proc_start_time(pid: int) -> Optional[str]:
    """Field 22 of /proc/<pid>/stat (start time in clock ticks), or None when
    /proc is unavailable. Guards against killing a recycled pgid."""
    try:
        with open(f"/proc/{pid}/stat") as fh:
            stat = fh.read()
        return stat[stat.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def kill_process_group(pgid: int, grace_s: float = 5.0) -> None:
    """SIGTERM the whole group, then SIGKILL whatever is left after grace_s.
    Silently ignores a group that is already gone."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.time() + grace_s
    while time.time() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_recorded_job_group(worker_index: int) -> None:
    """Kill the job process group a (dead) worker recorded, if it is still
    the same group. Called by the pool parent before respawning a child."""
    path = pgid_file(worker_index)
    try:
        with open(path) as fh:
            parts = fh.read().split()
    except OSError:
        return
    try:
        pgid = int(parts[0])
    except (IndexError, ValueError):
        pgid = 0
    recorded_start = parts[1] if len(parts) > 1 else None
    if pgid > 1:
        live_start = _proc_start_time(pgid)
        # Only skip when we can prove the pgid was recycled; without /proc
        # (or when the leader already exited) fall through and kill.
        if not (recorded_start and live_start and live_start != recorded_start):
            kill_process_group(pgid)
    try:
        os.unlink(path)
    except OSError:
        pass


def _b(v) -> str:
    """Bytes-or-str -> str. fakeredis and redis-py both hand back bytes
    unless decode_responses=True; we normalize here."""
    return v.decode() if isinstance(v, (bytes, bytearray)) else v


def _runner_cmd(config_path: str, inject_index: Optional[int] = None,
                campaign_id: Optional[str] = None) -> list:
    """Argv for the campaign runner. Module form, FIM_PYTHON override, a
    config PATH. When inject_index is set (parallel path) the runner
    runs ONLY that faultlist index and writes a one-row CSV; otherwise it runs
    the whole campaign (single-job path). campaign_id is the SHARED id
    every index job of one campaign must pass so they write under one output
    tree (else the consolidator only sees one index)."""
    py = os.environ.get("FIM_PYTHON", sys.executable)
    cmd = [py, "-m", "fim.scripts.run_campaign", config_path]
    if inject_index is not None:
        cmd += ["--inject-index", str(inject_index)]
        if campaign_id:
            cmd += ["--campaign-id", str(campaign_id)]
    return cmd


def _results_csv_from_line(text: str, cwd: Optional[str] = None) -> Optional[str]:
    """If a runner stdout line names the results CSV, return its path.

    run_campaign.py prints 'Results: <dir>/injections.csv' on success.
    Returns the existing path or None. A relative path is relative to the
    runner's working directory (a Run Tree for a Server API v1 Job).
    """
    idx = text.find("Results:")
    if idx == -1:
        return None
    path = text[idx + len("Results:"):].strip()
    if cwd and not os.path.isabs(path):
        path = os.path.join(cwd, path)
    if path.endswith("injections.csv") and os.path.isfile(path):
        return path
    return None


def _read_single_row(csv_path: str) -> Optional[dict]:
    """Read the first data row of a one-row injections.csv.

    None on OSError, or when a field is still larger than the raised
    limit. Callers then fall back to an rc-derived outcome for that one
    injection. A long but readable row is returned, so its outcome (sdc)
    is kept. One oversized cell must not escape this function: the job
    loop treats an exception here as a campaign-wide infrastructure failure.
    """
    import csv as _csv  # noqa: PLC0415

    from hfim_server.csv_fields import raise_injections_field_limit

    raise_injections_field_limit()
    try:
        with open(csv_path, newline="") as fh:
            for row in _csv.DictReader(fh):
                return row
    except (OSError, _csv.Error):
        return None
    return None


def _csv_int(row: dict, key: str) -> Optional[int]:
    raw = (row.get(key) or "").strip()
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _csv_duration_ms(row: dict) -> Optional[int]:
    raw = (row.get("execution_time") or "").strip()
    try:
        return int(round(float(raw) * 1000))
    except (TypeError, ValueError):
        return None


def _enrich_ledger_from_csv(ledger, cid: str, csv_path: str) -> None:
    """Fill the per-injection runs table + outcome tally from injections.csv.

    Mirrors the gateway's inline enrichment so the queue path records the
    same per-injection rows. injections.csv is the campaign's authoritative
    result, so we read it back rather than re-derive.
    Best-effort; callers record the terminal status first.
    """
    import csv as _csv  # noqa: PLC0415

    from hfim_server.csv_fields import raise_injections_field_limit

    raise_injections_field_limit()
    tally: dict = {}
    n = 0
    try:
        fh = open(csv_path, newline="")
    except OSError:
        return
    with fh:
        try:
            rows = list(_csv.DictReader(fh))
        except _csv.Error:
            return
        for row in rows:
            outcome = (row.get("outcome") or "unknown").strip()
            tally[outcome] = tally.get(outcome, 0) + 1
            n += 1

            def _int(key: str):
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

            ledger.record_run(
                job_id=f"{cid}-{row.get('injection_id') or n}",
                campaign_id=cid,
                outcome=outcome,
                register=(row.get("target_name") or None),
                bit_position=_int("bit_position"),
                icount=_int("instruction_count"),
                duration_ms=duration_ms,
            )
    ledger.record_finish(cid, 0, outcomes=tally, completed=n)


class WorkerAgent:
    """One Redis-Streams consumer. Construct with an injected client."""

    def __init__(
        self,
        client,
        worker_index: int = 0,
        ledger=None,
        runner_cmd: Callable[..., list] = _runner_cmd,
        reclaim_idle_ms: Optional[int] = None,
        job_timeout_s: Optional[int] = None,
    ):
        self.r = client
        self.worker_index = worker_index
        self.consumer = f"worker-{worker_index}"
        self.ledger = ledger
        self.runner_cmd = runner_cmd
        self.reclaim_idle_ms = (
            RECLAIM_IDLE_MS if reclaim_idle_ms is None else reclaim_idle_ms)
        self.job_timeout_s = (
            JOB_TIMEOUT_S if job_timeout_s is None else job_timeout_s)
        self._own_pending_checked = False
        self._last_reclaim: Optional[float] = None
        self._last_results_csv: Optional[str] = None
        self.ensure_group()

    def ensure_group(self) -> None:
        """Create the consumer group, tolerating BUSYGROUP if it exists."""
        try:
            self.r.xgroup_create(JOBS_STREAM, GROUP, id="0", mkstream=True)
        except Exception as exc:  # redis.exceptions.ResponseError on dupes
            if "BUSYGROUP" not in str(exc):
                raise

    # ----- enqueue (the gateway calls this) -----------------------------

    @staticmethod
    def enqueue(client, campaign_id: str, config_path: str,
                env: Optional[dict] = None, user: str = "",
                submitted: int = 0) -> str:
        """XADD one campaign job. Returns the Redis message id (str).

        The gateway calls this instead of spawning the runner when
        FIM_USE_QUEUE=1. The job carries everything the worker needs to
        reproduce what the gateway does inline.
        """
        job = {
            "campaign_id": campaign_id,
            "config_path": config_path,
            "env": env or {},
            "user": user,
            "submitted": submitted,
        }
        from hfim_server.jobsig import sign  # noqa: PLC0415
        msg_id = client.xadd(JOBS_STREAM, {"job": json.dumps(sign(job))})
        return _b(msg_id)

    # ----- consume ------------------------------------------------------

    def run_once(self, block_ms: int = 5000) -> int:
        """Process at most one batch of work, publish results, XACK.

        Order: on the first call, this consumer's OWN pending entries (a
        respawned worker inherits the dead one's name, so its unacked job is
        right there under id "0"); then, at most every RECLAIM_INTERVAL_S,
        entries other consumers abandoned (XAUTOCLAIM); then one new job.
        Returns the number of jobs processed (0 on timeout). Kept as a
        single-shot so tests can drive it deterministically; run_forever
        just loops on it.
        """
        processed = 0
        if not self._own_pending_checked:
            self._own_pending_checked = True
            processed += self._drain_own_pending()
        now = time.monotonic()
        if (self._last_reclaim is None
                or now - self._last_reclaim >= RECLAIM_INTERVAL_S):
            self._last_reclaim = now
            processed += self.reclaim_abandoned()
        if processed:
            return processed
        msgs = self.r.xreadgroup(
            GROUP, self.consumer, {JOBS_STREAM: ">"}, count=1, block=block_ms
        )
        if not msgs:
            return 0
        for _stream, entries in msgs:
            for msg_id, fields in entries:
                self._process(msg_id, fields)
                processed += 1
        return processed

    def _drain_own_pending(self) -> int:
        """Re-run entries delivered to this consumer name but never acked.

        One entry at a time, read just before it runs: only the running
        entry is heartbeated, so a batch read up front would hold stale
        copies of the others. A peer may reclaim one of them while an
        earlier one runs; re-reading finds it gone and never runs it a
        second time."""
        n = 0
        last = "0"
        while True:
            try:
                msgs = self.r.xreadgroup(
                    GROUP, self.consumer, {JOBS_STREAM: last}, count=1)
            except Exception:  # noqa: BLE001
                log.exception("reading own pending entries failed")
                return n
            entries = [e for _stream, es in msgs or [] for e in es]
            if not entries:
                return n
            msg_id, fields = entries[0]
            # The next read starts after this entry, so one left pending
            # (its outcome could not be recorded) is not taken again here.
            last = msg_id
            if not fields:
                # Entry was trimmed/deleted; nothing to run.
                self.r.xack(JOBS_STREAM, GROUP, msg_id)
                continue
            self._process(msg_id, fields, redelivered=True)
            n += 1

    def reclaim_abandoned(self, limit: int = 100) -> int:
        """XAUTOCLAIM entries idle longer than reclaim_idle_ms, one at a time,
        and run them here. Claiming one at a time means we never sit on a
        claimed-but-not-started backlog that could itself go idle.

        One pass walks the whole pending list: each XAUTOCLAIM examines at
        most COUNT x 10 entries and returns the cursor to continue from, so
        an empty page is not the end. The pass stops when the cursor wraps
        to 0-0 or after `limit` reclaimed entries. Restarting at 0-0 would
        never get past ten live, renewed entries."""
        n = 0
        cursor = "0-0"
        while n < limit:
            try:
                res = self.r.xautoclaim(
                    JOBS_STREAM, GROUP, self.consumer,
                    min_idle_time=self.reclaim_idle_ms, start_id=cursor,
                    count=1,
                )
            except Exception:  # noqa: BLE001
                log.exception("XAUTOCLAIM failed")
                return n
            cursor = _b(res[0]) if res else "0-0"
            entries = res[1] if res and len(res) > 1 else []
            for msg_id, fields in entries:
                if not fields:
                    self.r.xack(JOBS_STREAM, GROUP, msg_id)
                    continue
                log.warning("reclaimed abandoned job %s", _b(msg_id))
                self._process(msg_id, fields, redelivered=True)
                n += 1
            if cursor == "0-0":
                return n
        return n

    @contextlib.contextmanager
    def heartbeat(self, msg_id) -> Iterator[None]:
        """Renew this consumer's delivery of msg_id every _HEARTBEAT_S for
        as long as the block runs, so a long but healthy job is never
        XAUTOCLAIMed as abandoned. The renewal stops with the block, and with
        the process if the worker dies, so a stopped owner's entry goes idle
        and is reclaimed.

        When the OS refuses the thread, this raises HeartbeatUnavailable
        before the block starts: an unrenewed Job would be reclaimed by a
        peer while it still runs, and both would run it. The caller leaves
        the delivery pending and unacknowledged. It runs again, once and
        with renewal, after it has been idle FIM_RECLAIM_IDLE_MS, through
        the reclaim pass of any worker (this one included), or earlier if
        this worker restarts and drains its own pending entries. Each
        worker reads past it, so later entries are not held up."""
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(max(0.01, float(_HEARTBEAT_S))):
                try:
                    # JUSTID: resets the idle time without bumping the
                    # delivery count.
                    self.r.xclaim(JOBS_STREAM, GROUP, self.consumer,
                                  min_idle_time=0, message_ids=[msg_id],
                                  justid=True)
                except Exception:  # noqa: BLE001
                    pass
        t = threading.Thread(target=beat, daemon=True)
        try:
            t.start()
        except RuntimeError as exc:
            raise HeartbeatUnavailable(str(exc)) from exc
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=5)

    def _times_delivered(self, msg_id) -> Optional[int]:
        try:
            rows = self.r.xpending_range(
                JOBS_STREAM, GROUP, min=msg_id, max=msg_id, count=1)
            return int(rows[0]["times_delivered"]) if rows else None
        except Exception:  # noqa: BLE001
            return None

    def _process(self, msg_id, fields, redelivered: bool = False) -> None:
        # fields keys may be bytes; find the "job" field either way.
        raw = fields.get(b"job") if b"job" in fields else fields.get("job")
        try:
            job = json.loads(_b(raw))
            cid = job["campaign_id"]
        except Exception:  # noqa: BLE001
            # Undecodable: no campaign to record against, and retrying cannot
            # help. Ack so it does not come back forever.
            log.error("dropping undecodable job %s", _b(msg_id))
            self.r.xack(JOBS_STREAM, GROUP, msg_id)
            return
        # A job this user's gateway did not sign is not run: the stream is
        # reachable by every student who holds the shared redis password,
        # and running it would execute their config_path/env as this user.
        from hfim_server.jobsig import verify  # noqa: PLC0415
        if not verify(job):
            log.error("dropping unsigned or forged job %s (campaign %s)",
                      _b(msg_id), cid)
            self.r.xack(JOBS_STREAM, GROUP, msg_id)
            return
        if job.get("v1"):
            # A Job of a Server API v1 Submission.
            from hfim_server.v1.jobs import process  # noqa: PLC0415
            process(self, msg_id, job, redelivered=redelivered)
            return
        is_parallel = job.get("injection_index") is not None
        failure: Optional[str] = None
        rc = 1
        if self.ledger is not None:
            progress = getattr(self.ledger, "campaign_progress", None)
            status = (progress(cid) or {}).get("status") if progress else None
            if is_parallel and status in ("done", "failed", "cancelled",
                                          "cancelling"):
                # A campaign the gateway already failed (e.g. its enqueue
                # broke partway) will never close its count; running its
                # leftover jobs only burns the fleet. A finished one has
                # already consolidated, and its frozen inputs are gone. A
                # cancelled one ends here: its count never closes, and it
                # must not stay active in /healthz.
                if status == "cancelling":
                    self.ledger.mark_cancelled(cid)
                self.r.xack(JOBS_STREAM, GROUP, msg_id)
                return
            if not is_parallel and status in ("done", "failed", "cancelled"):
                # A whole-campaign job redelivered after its worker stamped
                # the finish but died before XACK. Running it again would
                # re-run every injection against inputs that were removed at
                # the finish and overwrite the real verdict with a failure.
                # Re-send the done frame in case the first one never went
                # out; a client that already has it has stopped reading.
                self._publish_done(cid, 0 if status == "done" else 1)
                self.r.xack(JOBS_STREAM, GROUP, msg_id)
                return
            if not is_parallel and status == "cancelling":
                # Cancelled while queued (hfim server update --force, or the
                # Member): never start it.
                self.ledger.mark_cancelled(cid)
                self._publish_done(cid, 1)
                self.r.xack(JOBS_STREAM, GROUP, msg_id)
                return
        if redelivered:
            if (is_parallel and self.ledger is not None
                    and self.ledger.has_run(self._job_id(job, cid))):
                # The run row is already durable (runs.job_id is the primary
                # key), so the previous consumer died after recording but
                # before XACK. Do not run or count it again; just make sure a
                # campaign whose count already closed still gets finalized.
                try:
                    self._finalize_if_stalled(job, cid)
                except Exception:  # noqa: BLE001
                    log.exception("finalizing stalled campaign %s failed", cid)
                    return
                self.r.xack(JOBS_STREAM, GROUP, msg_id)
                return
            deliveries = self._times_delivered(msg_id)
            if deliveries is not None and deliveries > MAX_DELIVERIES:
                failure = (f"job delivered {deliveries} times without "
                           f"completing (FIM_MAX_DELIVERIES={MAX_DELIVERIES})")
        if failure is None:
            try:
                rc = self._run_job(job, msg_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("job %s raised inside the worker", _b(msg_id))
                failure = f"worker exception: {exc!r}"
                self._last_results_csv = None
        if failure is not None:
            rc = 1
            try:
                publish_result(self.r, {
                    "job_id": cid,
                    "result": json.dumps({"line": f"infrastructure failure: {failure}"}),
                })
            except Exception:  # noqa: BLE001
                pass
        try:
            self._record_outcome(job, cid, rc, failure)
        except Exception:  # noqa: BLE001
            # Not durably recorded: leave the entry pending so it is reclaimed
            # (XAUTOCLAIM) and retried instead of silently lost.
            log.exception("could not record outcome of %s; leaving it pending",
                          _b(msg_id))
            return
        # XACK last, and only once the outcome is durable: a crash before this
        # leaves the message pending so it gets redelivered (at-least-once).
        self.r.xack(JOBS_STREAM, GROUP, msg_id)

    @staticmethod
    def _job_id(job: dict, cid: str) -> str:
        index = job.get("injection_index")
        return job.get("job_id") or f"{cid}-{int(index):08d}"

    def _record_outcome(self, job: dict, cid: str, rc: int,
                        failure: Optional[str]) -> None:
        is_parallel = job.get("injection_index") is not None
        # Terminal `done` frame for the gateway's SSE tail. There must be
        # EXACTLY ONE per campaign, or the gateway's _stream_results returns
        # on the first one it sees and the client tears down early (deleting
        # the shared config out from under the still-queued jobs). For the
        # parallel path the single done is emitted by the worker that closes
        # the injection count, after consolidation, inside _finish_parallel_job.
        # A whole-campaign job is itself the only job, so it emits
        # its done here.
        if is_parallel:
            if self.ledger is not None:
                last, final_rc, info = self._finish_parallel_job(
                    job, cid, rc, failure)
                if last:
                    self._publish_done(cid, final_rc, info)
            else:
                # No ledger means no fan-in counter; without it we cannot know
                # which job is last. Fall back to one done per job (degraded,
                # but only reachable with FIM_PERSIST off, which the parallel
                # path is not deployed with).
                self._publish_done(cid, rc)
        else:
            if self.ledger is not None:
                self._finish_whole_campaign(cid, rc)
                self._remove_inputs(cid)
            self._publish_done(cid, rc)

    def _remove_inputs(self, cid: str) -> None:
        """Drop the campaign's frozen inputs once its terminal status is
        durable. Only with a real ledger: without one a redelivered job
        cannot tell the campaign finished and would re-run against inputs
        that are gone. Best-effort, never raises."""
        if not getattr(self.ledger, "enabled", True):
            return
        try:
            from hfim_server.api.snapshot import (  # noqa: PLC0415
                remove_campaign_inputs,
            )
            remove_campaign_inputs(cid)
        except Exception:  # noqa: BLE001
            log.exception("removing inputs of %s failed", cid)

    def _publish_done(self, cid: str, rc: int,
                      info: Optional[dict] = None) -> None:
        frame = {"event": "done", "rc": rc}
        frame.update(info or {})
        publish_result(self.r, {"job_id": cid, "result": json.dumps(frame)})

    def _finish_whole_campaign(self, cid: str, rc: int) -> None:
        """Single-job path: the job ran the entire campaign. Stamp the terminal
        status and enrich from the full injections.csv (idempotent on cid)."""
        self.ledger.record_finish(cid, rc)
        csv_path = self._last_results_csv
        if rc == 0 and csv_path:
            try:
                _enrich_ledger_from_csv(self.ledger, cid, csv_path)
            except Exception:  # noqa: BLE001
                pass

    def _finish_parallel_job(self, job: dict, cid: str, rc: int,
                             failure: Optional[str] = None):
        """Parallel path: the job ran ONE injection and wrote a one-row CSV.

        Record that single run row and atomically check whether this was the
        last of the N expanded jobs. The worker that closes the count (and
        only that one) consolidates the per-index rows into one injections.csv
        and stamps the campaign finished with the merged tally. A failed
        injection (rc != 0) still counts toward completion so the campaign can
        finish; its row carries outcome 'error' ('infrastructure_failure' when
        the worker itself failed around it).

        Returns (last, final_rc, info): last is True only for the worker that
        closed the count - that worker is responsible for emitting the
        campaign's single terminal done frame. final_rc is the campaign-level
        return code (0 once the fleet finished, even if individual injections
        errored - an errored injection is a valid outcome, not a campaign
        failure). info carries partial/completed/submitted for the done frame
        when fewer rows than submitted were consolidated."""
        csv_path = None if failure else self._last_results_csv
        run = _read_single_row(csv_path) if csv_path else None
        # No CSV row means the injection produced no verdict.
        # A clean return code is NOT evidence of masking (nothing was
        # compared against golden), so never default to "masked".
        if failure:
            outcome = "infrastructure_failure"
        else:
            outcome = (run.get("outcome") if run else None) or (
                "infrastructure_failure" if rc == 0 else "error"
            )
        last = self.ledger.record_run_and_check_complete(
            job_id=self._job_id(job, cid),
            campaign_id=cid,
            outcome=outcome,
            register=(run.get("target_name") if run else None) or None,
            bit_position=_csv_int(run, "bit_position") if run else None,
            icount=_csv_int(run, "instruction_count") if run else None,
            duration_ms=_csv_duration_ms(run) if run else None,
        )
        if not last:
            return (False, rc, None)
        final_rc, info = self._finalize_parallel_campaign(job, cid, csv_path)
        # Every job of the campaign has recorded its run, so no runner still
        # reads the frozen inputs.
        self._remove_inputs(cid)
        return (True, final_rc, info)

    def _finalize_if_stalled(self, job: dict, cid: str) -> None:
        """A redelivered job found its run row already recorded. If that row
        closed the count but the worker died before consolidating, the
        campaign would sit in 'running' forever; finish it here."""
        prog = self.ledger.campaign_progress(cid)
        if not prog or prog.get("status") in ("done", "failed", "cancelled"):
            return
        submitted = int(prog.get("submitted") or 0)
        if submitted > 0 and int(prog.get("completed") or 0) >= submitted:
            final_rc, info = self._finalize_parallel_campaign(job, cid, None)
            self._remove_inputs(cid)
            self._publish_done(cid, final_rc, info)

    @staticmethod
    def _load_config(job: dict) -> Optional[dict]:
        cfg_path = job.get("config_path")
        if not cfg_path or not os.path.isfile(cfg_path):
            return None
        try:
            from hfim_server.campaign_config import resolve_campaign  # noqa: PLC0415
            return dict(resolve_campaign(cfg_path))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _parallel_out_dir(cid: str, cfg: Optional[dict],
                          csv_path: Optional[str]) -> Optional[str]:
        """<out> for the campaign: from the per-index CSV we wrote when we
        have one (<out>/injections/<i>/injections.csv), else from the config's
        output_dir + cid, which is where the gateway pre-created the shared
        tree. The fallback is what lets a campaign whose CLOSING job failed
        (no CSV of its own) still consolidate the other N-1 rows."""
        if csv_path:
            return os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(csv_path))))
        out_root = str((cfg or {}).get("output_dir") or "results")
        if not os.path.isabs(out_root):
            out_root = os.path.join(os.environ.get("FIM_ROOT", os.getcwd()),
                                    out_root)
        out_dir = os.path.join(out_root, cid)
        return out_dir if os.path.isdir(out_dir) else None

    @staticmethod
    def _missing_indices(out_dir: str, expected: int) -> list:
        """Indices with no per-index CSV. Prefer the list core writes into
        metadata.json when it knows it; otherwise look on disk."""
        try:
            with open(os.path.join(out_dir, "metadata.json")) as fh:
                meta = json.load(fh)
            if isinstance(meta.get("missing_indices"), list):
                return meta["missing_indices"]
        except (OSError, ValueError, AttributeError):
            pass
        # Core writes injections/<injection_id:04d>/ (1-based), not <index>.
        return [
            i for i in range(1, expected + 1)
            if not os.path.isfile(os.path.join(
                out_dir, "injections", str(i).zfill(4), "injections.csv"))
        ]

    def _finalize_parallel_campaign(self, job: dict, cid: str,
                                    csv_path: Optional[str]):
        """Consolidate the per-index rows and stamp the terminal status.
        Returns (final_rc, info) where info is {} for a complete campaign and
        {"partial": True, "completed": n, "submitted": N} when only n of the
        N submitted injections produced a row."""
        # Load the campaign config so the consolidated report.tsv/metadata.json
        # carry benchmark/seed/fault_model. Best-effort: if the config can't be
        # read, the summary files still get written with blank identity fields
        # rather than failing the campaign's terminal stamp.
        cfg = self._load_config(job)
        # A v1 Job names its campaign's directory in the Run Tree.
        out_dir = job.get("out_dir") or self._parallel_out_dir(cid, cfg, csv_path)
        # What was fanned out, not what the config says: a faultlist replay
        # capped with -n runs fewer rows than the CSV holds, and consolidate
        # would otherwise report the rest as missing.
        expected = int(self.ledger.campaign_progress(cid).get("submitted") or 0)
        try:
            if out_dir is None:
                raise FileNotFoundError(f"no output tree for campaign {cid}")
            from fim.analysis.consolidate import consolidate  # noqa: PLC0415
            try:
                _merged, tally, n = consolidate(
                    out_dir, config=cfg, campaign_id=cid,
                    expected_count=expected or None)
            except TypeError:
                # An installed core older than expected_count.
                _merged, tally, n = consolidate(out_dir, config=cfg,
                                                campaign_id=cid)
        except Exception:  # noqa: BLE001
            # Consolidation failed; still stamp a terminal status so the
            # campaign does not hang in 'running' forever.
            log.exception("consolidation failed for %s", cid)
            self.ledger.record_finish(cid, 1)
            return (1, {})
        info: dict = {}
        if expected and n < expected:
            missing = self._missing_indices(out_dir, expected)
            info = {"partial": True, "completed": n, "submitted": expected}
            self.ledger.record_note(
                cid, "partial",
                json.dumps({"completed": n, "submitted": expected,
                            "missing_indices": missing}))
            shown = ", ".join(str(i) for i in missing[:20])
            more = " ..." if len(missing) > 20 else ""
            publish_result(self.r, {"job_id": cid, "result": json.dumps({
                "line": f"partial: {n}/{expected} injections produced a "
                        f"result (missing indices: {shown}{more})"})})
        if expected and n == 0:
            # Nothing at all to report: that is a failed campaign, not an
            # empty success.
            self.ledger.record_finish(cid, 1, outcomes=tally, completed=0)
            return (1, info)
        self.ledger.record_finish(cid, 0, outcomes=tally, completed=n)
        return (0, info)

    def _record_pgid(self, pgid: int) -> None:
        path = pgid_file(self.worker_index)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(f"{pgid} {_proc_start_time(pgid) or ''}\n")
        except OSError:
            pass

    def _clear_pgid(self) -> None:
        try:
            os.unlink(pgid_file(self.worker_index))
        except OSError:
            pass

    def _run_job(self, job: dict, msg_id=None, on_line=None, cancelled=None) -> int:
        """Shell out to the campaign runner, streaming stdout lines to the
        results stream so the gateway can relay them live.

        A job that carries injection_index (expanded job) runs ONE
        injection via --inject-index; a job without it (single job)
        runs the whole campaign. Same runner, same config either way.

        The runner starts in its own session, so it and everything it spawns
        (QEMU, GDB, feeders) share one process group. That group is killed
        when the job exceeds its wall-clock cap and again after the runner
        exits, so nothing a job started can outlive it. The pgid is recorded
        on disk so the --pool parent can kill the tree if this worker dies."""
        config_path = job["config_path"]
        if not os.path.isfile(config_path):
            publish_result(self.r, {
                "job_id": job["campaign_id"],
                "result": json.dumps(
                    {"line": f"config_path not found: {config_path}"}),
            })
            return 2
        inject_index = job.get("injection_index")
        env = os.environ.copy()
        # Per-worker port/workdir isolation so N workers on one host
        # do not collide on GDB/QMP/m5 ports or the gem5 m5out scratch dir.
        env.update(worker_env_overlay(self.worker_index))
        env.update(job.get("env") or {})
        env.setdefault("PYTHONUNBUFFERED", "1")
        # Single jobs (no index) call runner_cmd with one arg, so a 1-arg
        # runner_cmd (the default and the test fakes) still works; only the
        # parallel path passes the index + the SHARED campaign id so
        # all N indices write under one output tree.
        argv = (
            self.runner_cmd(config_path, inject_index, job.get("campaign_id"))
            if inject_index is not None
            else self.runner_cmd(config_path)
        )
        # A Server API v1 Job adds its own flags (--golden-key, the shared
        # --campaign-id of a whole-campaign Job).
        argv = list(argv) + [str(a) for a in job.get("extra_args") or []]
        # A whole-campaign job legitimately runs for hours, so the per-job cap
        # only applies to per-injection jobs unless FIM_CAMPAIGN_JOB_TIMEOUT_S
        # asks for one.
        timeout_s = (self.job_timeout_s if inject_index is not None
                     else _env_int("FIM_CAMPAIGN_JOB_TIMEOUT_S", 0))
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env=env,
            cwd=env.get("FIM_ROOT", os.getcwd()),
            start_new_session=True,
        )
        pgid = proc.pid
        self._record_pgid(pgid)
        stop = threading.Event()
        timed_out = threading.Event()

        was_cancelled = threading.Event()

        def _watch() -> None:
            start = time.monotonic()
            next_beat = start + _HEARTBEAT_S
            next_check = start
            while not stop.wait(0.5):
                now = time.monotonic()
                if timeout_s > 0 and now - start >= timeout_s:
                    timed_out.set()
                    kill_process_group(pgid)
                    return
                if cancelled is not None and now >= next_check:
                    next_check = now + 1.0
                    try:
                        stop_now = cancelled()
                    except Exception:  # noqa: BLE001
                        stop_now = False
                    if stop_now:
                        # Cancel kills a running Job too: the whole
                        # process group goes.
                        was_cancelled.set()
                        kill_process_group(pgid, grace_s=2.0)
                        return
                if msg_id is not None and now >= next_beat:
                    next_beat = now + _HEARTBEAT_S
                    # Heartbeat: re-claiming our own entry resets its idle
                    # time (JUSTID: no delivery-count bump), so a long healthy
                    # job is never mistaken for an abandoned one.
                    try:
                        self.r.xclaim(JOBS_STREAM, GROUP, self.consumer,
                                      min_idle_time=0, message_ids=[msg_id],
                                      justid=True)
                    except Exception:  # noqa: BLE001
                        pass

        watcher = threading.Thread(target=_watch, daemon=True)
        watcher.start()
        assert proc.stdout is not None
        self._last_results_csv = None
        try:
            for raw in proc.stdout:
                line = raw.rstrip("\n")
                if on_line is not None:
                    on_line(line)
                else:
                    publish_result(self.r, {
                        "job_id": job["campaign_id"],
                        "result": json.dumps({"line": line}),
                    })
                found = _results_csv_from_line(line, env.get("FIM_ROOT"))
                if found is not None:
                    self._last_results_csv = found
            rc = proc.wait()
        finally:
            stop.set()
            # Reap anything the runner left behind in its group (a QEMU or
            # feeder that outlived it), then the runner itself if we got here
            # through an exception.
            kill_process_group(pgid, grace_s=2.0)
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            self._clear_pgid()
        if timed_out.is_set():
            publish_result(self.r, {
                "job_id": job["campaign_id"],
                "result": json.dumps({"line": (
                    f"job exceeded its {timeout_s}s wall-clock cap "
                    "(FIM_JOB_TIMEOUT_S); killed its process tree")}),
            })
            return 124
        if was_cancelled.is_set():
            return 130
        return rc

    def run_forever(self, poll_sleep: float = 0.0) -> None:  # pragma: no cover
        """Loop run_once until killed. Used by __main__; not unit-tested
        (it never returns). A transient error (redis restart, a ledger lock
        timeout) is logged and retried instead of killing the worker."""
        while True:
            try:
                n = self.run_once()
            except Exception:  # noqa: BLE001
                log.exception("worker loop error; retrying")
                time.sleep(max(poll_sleep, 1.0))
                continue
            if n == 0 and poll_sleep:
                time.sleep(poll_sleep)
