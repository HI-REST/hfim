# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Campaign expander.

The single-job queue path enqueues a campaign as ONE job; the worker runs the
runner which loops over all injections in-process. The expander instead
expands the campaign into N per-injection jobs up front, so a fleet of workers can each pull ONE
injection (by index) and run it independently -- real parallelism.

Fidelity is by INDEX, not by re-deriving the fault. Drawing target/bit/seed
here from a private random.Random(seed) would use a DIFFERENT PRNG stream and
draw order than base_campaign._generate_faultlist (which draws
icount -> target -> bit from one self.prng), so the per-injection fault would
not match the single-process row and the tally could not be byte-identical.
So the expander carries only (campaign_id, index, config_path); the
worker runs `run_campaign.py --inject-index <i>`, which regenerates the SAME
faultlist the single-process run uses and executes spec i. Index i here ==
index i there, by construction. That is the property test_parallel_e2e.py
pins against the single-process injections.csv.
"""
from dataclasses import dataclass, field
from typing import Iterable, Iterator, Optional
import json

from hfim_server.jobsig import load_or_create_key, sign
from hfim_server.worker.agent import JOBS_STREAM


@dataclass
class InjectionJob:
    """One expanded injection. job_id is f"{campaign_id}-{i:08d}".

    Carries ONLY the campaign id, the faultlist index, and the config path.
    The worker regenerates the campaign faultlist and runs spec `index`, so no
    fault parameters are carried on the wire -- the index IS the fault."""
    job_id: str
    campaign_id: str
    injection_index: int
    config_path: str
    env: dict = field(default_factory=dict)
    user: str = ""

    def to_wire(self) -> dict:
        """The dict the worker consumes. Same envelope as the single-job
        plus injection_index, so the same worker code runs one injection."""
        return {
            "job_id": self.job_id,
            "campaign_id": self.campaign_id,
            "injection_index": self.injection_index,
            "config_path": self.config_path,
            "env": self.env,
            "user": self.user,
        }


def expand(
    campaign_id: str,
    num_injections: int,
    config_path: str,
    env: Optional[dict] = None,
    user: str = "",
) -> Iterator[InjectionJob]:
    """Yield one InjectionJob per faultlist index [0, num_injections).

    Deterministic and trivial: index i -> job i. No fault draw happens here;
    the worker's `run_campaign.py --inject-index i` regenerates the campaign
    faultlist and runs spec i, which is byte-identical to single-process
    index i for the same seed. That keeps the parallel and single-process
    tallies identical regardless of which worker runs which index.
    """
    env = env or {}
    for i in range(num_injections):
        yield InjectionJob(
            job_id=f"{campaign_id}-{i:08d}",
            campaign_id=campaign_id,
            injection_index=i,
            config_path=config_path,
            env=env,
            user=user,
        )


class EnqueueError(RuntimeError):
    """enqueue_batch failed partway. `enqueued` jobs (whole pipelined
    batches) are already on the stream; the rest never made it."""

    def __init__(self, enqueued: int):
        super().__init__(f"enqueue failed after {enqueued} jobs")
        self.enqueued = enqueued


def enqueue_batch(client, jobs: Iterable[InjectionJob],
                  batch_size: int = 1000) -> int:
    """XADD expanded jobs onto campaign_jobs in pipelined batches.

    Returns the number of jobs enqueued. Batching keeps a million-injection
    campaign from issuing a million synchronous round-trips; the wire shape
    of each message ({"job": json}) is identical to the single-job
    enqueue, so the same worker code consumes both.

    Each batch is a MULTI/EXEC pipeline, so it lands whole or not at all. If
    one fails, raises EnqueueError carrying how many jobs did land, so the
    caller can fail the campaign instead of leaving it waiting forever for
    jobs that were never queued.
    """
    key = load_or_create_key()
    n = 0
    done = 0
    pipe = client.pipeline()
    pending = 0
    try:
        for job in jobs:
            pipe.xadd(JOBS_STREAM, {"job": json.dumps(sign(job.to_wire(), key))})
            pending += 1
            n += 1
            if pending >= batch_size:
                pipe.execute()
                done = n
                pipe = client.pipeline()
                pending = 0
        if pending:
            pipe.execute()
            done = n
    except Exception as exc:
        raise EnqueueError(done) from exc
    return n
