# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Parallel Campaign Runner
========================
Distributes a pre-generated faultlist across N independent workers, each
running their own QEMU+GDB instance with a private qcow2 copy.

Architecture
------------

  CampaignRunner (run_campaign.py)
       │
       ▼
  ParallelExecutor.run(faultlist, campaign, num_workers)
       │
       ├── _setup_worker_qcow2(worker_id)   # parallel cp, ~35ms for 32
       │
       ├── ThreadPoolExecutor(max_workers=N)
       │       worker_0 → InjectionWorker(slice_0) → queue
       │       worker_1 → InjectionWorker(slice_1) → queue
       │       ...
       │       worker_N → InjectionWorker(slice_N) → queue
       │
       └── ResultCollector (main thread)
               reads queue as results arrive
               logs Progress: done/total
               returns ordered List[InjectionResult]

Each InjectionWorker:
  - Receives a BaseCampaign *class* + config_path + port offsets
  - Instantiates its own campaign (own QEMU/GDB/state)
  - Takes fresh kernel-allocated gdb/qmp ports for every QEMU it launches,
    and its private snapshot file
  - Calls _run_single_injection_from_spec() for each assigned fault
  - Pushes results to the shared queue
  - Cleans up its qcow2 on exit

Thread safety:
  - faultlist is read-only after generation (no mutation)
  - InjectionFileWriter uses per-injection numbered dirs (0001/, 0002/)
    → no two workers ever write to the same directory
  - queue.Queue is thread-safe by design
  - The only shared write path is the results queue
"""

from __future__ import annotations

import copy
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import List, Optional, Type, TYPE_CHECKING

if TYPE_CHECKING:
    from fim.campaigns.base_campaign import BaseCampaign, FaultSpec, InjectionResult


logger = logging.getLogger("fim.parallel")


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------
# A worker has no ports of its own. Its campaign asks the kernel for a free
# gdb and qmp port right before each QEMU launch (RunContext.
# fresh_ports_per_launch), so workers of campaigns running at the same time
# on one host, or of other users, never share a port. Fixed base-plus-index
# ports did: worker k of every concurrent campaign got the same pair, and one
# campaign's controller then quit or resumed another campaign's QEMU.


# ---------------------------------------------------------------------------
# qcow2 helpers
# ---------------------------------------------------------------------------

def _find_golden_qcow2(campaign) -> Optional[str]:
    """Absolute path to the snapshot the campaign restores, or None. The
    campaign resolved its Golden and Checkpoint at setup (golden_gate)."""
    candidate = os.path.join(campaign._snapshot_dir(), "snapshot.qcow2")
    return os.path.abspath(candidate) if os.path.isfile(candidate) else None


def _copy_qcow2(src: str, dest: str) -> None:
    """Copy a qcow2 file.  Fast on same filesystem (reflink-aware via cp)."""
    # Try copy-on-write reflink first (Linux, same fs) - falls back to full copy
    try:
        subprocess.run(
            ["cp", "--reflink=auto", src, dest],
            check=True, capture_output=True
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        shutil.copy2(src, dest)


def _setup_worker_qcow2s(golden_qcow2: str, num_workers: int,
                          work_dir: str) -> List[str]:
    """
    Create N private qcow2 copies in parallel.  Returns list of paths.
    35ms for 32 copies of a 1.4 MB file on the target machine.
    """
    paths = [os.path.join(work_dir, f"worker_{i}.qcow2")
             for i in range(num_workers)]

    threads = []
    errors = []

    def _copy(src, dst):
        try:
            _copy_qcow2(src, dst)
        except Exception as e:
            errors.append(e)

    for p in paths:
        t = threading.Thread(target=_copy, args=(golden_qcow2, p), daemon=True)
        t.start()
        threads.append(t)

    for t in threads:
        t.join()

    if errors:
        raise RuntimeError(f"qcow2 copy failed: {errors[0]}")

    return paths


# ---------------------------------------------------------------------------
# Result collector
# ---------------------------------------------------------------------------

class ParallelCampaignError(Exception):
    """An injection failed under continue_on_error: false: the parallel run
    stops, as the sequential loop does, instead of reporting a partial
    result as complete."""


class ResultCollector:
    """
    Receives InjectionResult objects from worker threads via a queue.

    Runs on the main thread.  Logs progress and collects results in
    arrival order, then sorts by injection_id before returning.

    Workers also report two kinds of failure. put_error() names an
    injection a worker could not run (its simulator did not start): the
    collector turns it into a framework failure row, so every injection
    keeps one row. put_fatal() is the first failure under
    continue_on_error: false: it sets `cancel`, workers start no further
    injection, and the executor raises ParallelCampaignError.
    """

    def __init__(self, total: int, progress_interval: int = 1,
                 continue_on_error: bool = True):
        self._q: queue.Queue = queue.Queue()
        self._total = total
        self._done = 0
        self._results: List[InjectionResult] = []
        self._progress_interval = progress_interval
        self._lock = threading.Lock()
        self.continue_on_error = continue_on_error
        self.cancel = threading.Event()
        self.fatal: Optional[tuple] = None

    def put(self, result: "InjectionResult") -> None:
        """Called by worker threads to submit a completed result."""
        self._q.put(result)

    def put_error(self, injection_id: int, error: str) -> None:
        """Submit a sentinel error result."""
        self._q.put(("error", injection_id, error))

    def put_fatal(self, injection_id: Optional[int], error: str) -> None:
        """The first failure under continue_on_error: false. Stops dispatch.
        injection_id is None for a worker that failed before it held one."""
        with self._lock:
            if self.fatal is None:
                self.fatal = (injection_id, error)
        self.cancel.set()

    def raise_fatal(self) -> None:
        if self.fatal is not None:
            injection_id, error = self.fatal
            if injection_id is None:
                raise ParallelCampaignError(error)
            raise ParallelCampaignError(f"injection {injection_id} failed: {error}")

    def collect(self, workers_done=None, error_row=None) -> List["InjectionResult"]:
        """
        Block until every injection is accounted for, or until the workers
        stop (`workers_done` returns True) and the queue is empty. Returns
        one result per injection_id, sorted. `error_row(injection_id,
        message)` builds the row of an injection a worker could not run.
        """
        by_id: dict = {}
        unrowed: set = set()
        while self._done < self._total:
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                if workers_done is not None and workers_done() and self._q.empty():
                    break
                continue

            if isinstance(item, tuple) and item[0] == "error":
                _, injection_id, error = item
                logger.warning(f"Worker error for injection {injection_id}: {error}")
                if injection_id in by_id or injection_id in unrowed:
                    continue
                if error_row is None:
                    # No row can be built: the injection is accounted for,
                    # so collect() still ends, but it has no row.
                    unrowed.add(injection_id)
                    self._done += 1
                    continue
                item = error_row(injection_id, str(error))
            if item.injection_id in by_id:
                continue
            by_id[item.injection_id] = item

            self._done += 1

            if self._done % self._progress_interval == 0 or self._done == self._total:
                logger.info(f"Progress: {self._done}/{self._total}")

        # Sort by injection_id to restore deterministic ordering
        self._results = sorted(by_id.values(), key=lambda r: r.injection_id)
        return self._results


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

class InjectionWorker:
    """
    Runs a slice of the faultlist in its own QEMU+GDB instance.

    Each worker:
      1. Instantiates a fresh campaign object with patched ports + qcow2
      2. Calls setup() to initialize QEMU/GDB controllers (no QEMU started yet)
      3. Loops over assigned fault_specs, calling _run_single_injection_from_spec
      4. Pushes each InjectionResult to the ResultCollector queue
      5. Tears down and deletes its private qcow2
    """

    def __init__(
        self,
        worker_id: int,
        campaign_class: Type["BaseCampaign"],
        config_path: str,
        fault_specs: List["FaultSpec"],
        collector: ResultCollector,
        qcow2_path: Optional[str],
    ):
        self.worker_id = worker_id
        self.campaign_class = campaign_class
        self.config_path = config_path
        self.fault_specs = fault_specs
        self.collector = collector
        self.qcow2_path = qcow2_path
        self.logger = logging.getLogger(f"fim.parallel.worker.{worker_id}")
        self._reported: set = set()

    def run(self) -> None:
        """Execute all assigned fault specs.  Called in a worker thread."""
        campaign = None
        try:
            campaign = self._build_campaign()
            campaign.setup()
            # Inject instruction counts (loaded during main campaign setup)
            # These are read from golden trace.json - same for all workers
            self._run_faults(campaign)
        except Exception as e:
            self.logger.error(f"Worker {self.worker_id} failed: {e}", exc_info=True)
            unreported = [spec.index + 1 for spec in self.fault_specs
                          if spec.index + 1 not in self._reported]
            if not self.collector.continue_on_error:
                # Under continue_on_error: false a worker that cannot run
                # its injections fails the campaign, as setup would. A
                # worker that failed before it took any injection (the
                # sampled queue hands them out one at a time) fails it too.
                self.collector.put_fatal(
                    unreported[0] if unreported else None,
                    str(e) if unreported else f"worker {self.worker_id} did not start: {e}")
            else:
                # The injections this worker had not reported become
                # framework failure rows; the reported ones keep theirs.
                for injection_id in unreported:
                    self.collector.put_error(injection_id, str(e))
        finally:
            if campaign is not None:
                try:
                    campaign.teardown()
                except Exception:
                    pass
            if self.qcow2_path and os.path.isfile(self.qcow2_path):
                try:
                    os.unlink(self.qcow2_path)
                except Exception:
                    pass

    def _build_campaign(self) -> "BaseCampaign":
        """
        Instantiate campaign with per-launch ports and private qcow2.

        Both are Run Facts of this worker: they go into the campaign's
        RunContext before setup(), never into its configuration.
        """
        campaign = self.campaign_class(self.config_path)
        campaign.run_context.fresh_ports_per_launch = True

        # Point campaign to worker's private qcow2 so it doesn't copy the
        # golden again (setup() would overwrite our path otherwise).
        if self.qcow2_path:
            campaign.run_context.worker_qcow2 = self.qcow2_path

        # Give each worker a unique campaign_id to avoid output dir collisions
        # (output dir = results/<campaign_id>/ - we want ONE shared dir,
        # so workers reuse the parent campaign's output_dir set externally)
        return campaign

    def _run_faults(self, campaign: "BaseCampaign") -> None:
        """Loop over assigned specs, push results to collector."""
        for fault_spec in self.fault_specs:
            injection_id = fault_spec.index + 1
            if self.collector.cancel.is_set():
                # Another injection failed the campaign: start no more.
                self._reported.add(injection_id)
                continue
            attempt_started = time.time()
            try:
                result = campaign._run_single_injection_from_spec(fault_spec)
                self.collector.put(result)
                self._reported.add(injection_id)
            except Exception as e:
                self.logger.warning(
                    f"Injection {injection_id} failed on worker {self.worker_id}: {e}"
                )
                if campaign.results_plan.continue_on_error:
                    err_result = campaign._create_error_result(
                        injection_id, str(e), fault_spec=fault_spec,
                        elapsed_s=time.time() - attempt_started)
                    self.collector.put(err_result)
                    self._reported.add(injection_id)
                    try:
                        campaign._cleanup_injection()
                    except Exception:
                        pass
                else:
                    self.collector.put_fatal(injection_id, str(e))
                    self._reported.add(injection_id)
                    raise


# ---------------------------------------------------------------------------
# Parallel executor
# ---------------------------------------------------------------------------

class ParallelExecutor:
    """
    Entry point for parallel campaign execution.

    Usage (from run_campaign.py):

        if config.get('num_workers', 1) > 1:
            executor = ParallelExecutor(num_workers=config['num_workers'])
            results = executor.run(campaign, faultlist)
        else:
            results = campaign.run_sequential(faultlist)
    """

    def __init__(self, num_workers: int):
        if num_workers < 1:
            raise ValueError("num_workers must be >= 1")
        self.num_workers = num_workers
        self.logger = logging.getLogger("fim.parallel")

    def run(
        self,
        campaign: "BaseCampaign",
        faultlist: List["FaultSpec"],
        sampler=None,
    ) -> List["InjectionResult"]:
        """
        Execute faultlist in parallel.

        With `sampler` (a SamplingController, the campaign has `sampling:`)
        the faultlist is the cap and workers pull indices from one queue in
        index order instead of owning a fixed slice; the main thread hands
        every result to the controller, which decides on the contiguous
        prefix only and stops the queue. Without it the static partition
        below is unchanged.

        Args:
            campaign:   Already-setup campaign instance.  Used for its config,
                        output_dir, instruction counts, and campaign class.
            faultlist:  Pre-generated list of FaultSpec (read-only).

        Returns:
            List of InjectionResult sorted by injection_id (deterministic order).
        """
        n = min(self.num_workers, len(faultlist))
        self.logger.info(
            f"Parallel execution: {len(faultlist)} injections across {n} workers"
        )

        golden_qcow2 = _find_golden_qcow2(campaign)

        # Create temp dir for worker qcow2s - cleaned up on exit
        work_dir = tempfile.mkdtemp(prefix="fim_parallel_")
        self.logger.info(f"Worker work dir: {work_dir}")

        try:
            if sampler is not None:
                return self._execute_sampled(campaign, faultlist, n, golden_qcow2,
                                             work_dir, sampler)
            return self._execute(campaign, faultlist, n, golden_qcow2, work_dir)
        finally:
            # work_dir holds worker qcow2s - each worker deletes its own,
            # but rmdir cleans up the dir itself
            try:
                shutil.rmtree(work_dir, ignore_errors=True)
            except Exception:
                pass

    def _execute(
        self,
        campaign: "BaseCampaign",
        faultlist: List["FaultSpec"],
        n: int,
        golden_qcow2: Optional[str],
        work_dir: str,
    ) -> List["InjectionResult"]:
        campaign_class = type(campaign)
        config_path = campaign.config_path  # stored by BaseCampaign.__init__

        # --- Setup private qcow2s in parallel ---
        qcow2_paths: List[Optional[str]] = [None] * n
        if golden_qcow2:
            self.logger.info(f"Copying qcow2 for {n} workers...")
            t0 = time.monotonic()
            qcow2_paths = _setup_worker_qcow2s(golden_qcow2, n, work_dir)
            self.logger.info(
                f"qcow2 copies ready in {(time.monotonic()-t0)*1000:.0f}ms"
            )
        elif (campaign.campaign_spec.checkpoint_stated
              or campaign.campaign_spec.checkpoint_locations):
            self.logger.warning(
                "No golden qcow2 found - workers will run without snapshot"
            )
        else:
            # No checkpoints asked for: every injection boots from reset,
            # which is the normal path, not a degraded one.
            self.logger.info("No checkpoints configured: each injection boots from reset")

        # --- Distribute faultlist evenly across workers ---
        slices = self._partition(faultlist, n)

        # --- Result collector ---
        collector = ResultCollector(
            total=len(faultlist),
            progress_interval=max(1, len(faultlist) // 20),  # ~5% granularity
            continue_on_error=campaign.results_plan.continue_on_error,
        )

        # --- Share output_dir and instruction counts with workers ---
        # Workers need to write into the same output dir and know instruction counts.
        # We inject these via config keys (read by _run_single_injection_from_spec
        # and _start_qemu_for_injection internally via self.output_dir / self.*icount).
        # The cleanest approach: after each worker builds its campaign instance,
        # we set these attributes before setup() runs.  We do this by having the
        # worker call a post-init hook we pass in.
        shared_output_dir = campaign.output_dir
        total_instructions = campaign.total_instructions
        fim_init_icount = campaign.fim_init_icount

        # --- Launch workers ---
        futures = []
        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="fim-worker") as pool:
            for worker_id in range(n):
                worker = _WorkerWithSharedState(
                    worker_id=worker_id,
                    campaign_class=campaign_class,
                    config_path=config_path,
                    fault_specs=slices[worker_id],
                    collector=collector,
                    qcow2_path=qcow2_paths[worker_id],
                    shared_output_dir=shared_output_dir,
                    total_instructions=total_instructions,
                    fim_init_icount=fim_init_icount,
                    golden_key=campaign.run_context.golden_key,
                    allow_stale=bool(campaign.run_context.allow_stale),
                )
                futures.append(pool.submit(worker.run))

            # Collect results on main thread while workers run
            results = collector.collect(
                workers_done=lambda: all(f.done() for f in futures),
                error_row=lambda iid, msg: campaign._create_error_result(
                    iid, msg, outcome="infrastructure_failure"))
            # save_partial() reads campaign.results.
            campaign.results = list(results)

        # Propagate any worker exceptions (non-fatal ones were already recorded)
        for f in futures:
            exc = f.exception()
            if exc:
                self.logger.error(f"Worker raised: {exc}")
        collector.raise_fatal()

        self.logger.info(
            f"Parallel execution complete: {len(results)}/{len(faultlist)} results collected"
        )
        return results

    def _worker_qcow2s(self, campaign, n, golden_qcow2, work_dir) -> List[Optional[str]]:
        if golden_qcow2:
            self.logger.info(f"Copying qcow2 for {n} workers...")
            return _setup_worker_qcow2s(golden_qcow2, n, work_dir)
        return [None] * n

    def _execute_sampled(
        self,
        campaign: "BaseCampaign",
        faultlist: List["FaultSpec"],
        n: int,
        golden_qcow2: Optional[str],
        work_dir: str,
        sampler,
    ) -> List["InjectionResult"]:
        """Queue dispatch with the central stop check (sampling)."""
        from fim.campaigns.sampling_runner import WORKERS_FAILED
        qcow2_paths = self._worker_qcow2s(campaign, n, golden_qcow2, work_dir)
        dispatch = SampledDispatch(faultlist, sampler)
        collector = ResultCollector(
            total=len(faultlist),
            continue_on_error=campaign.results_plan.continue_on_error)
        results = {}
        futures = []
        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="fim-worker") as pool:
            for worker_id in range(n):
                worker = _SampledWorker(
                    worker_id=worker_id,
                    campaign_class=type(campaign),
                    config_path=campaign.config_path,
                    fault_specs=[],
                    collector=collector,
                    qcow2_path=qcow2_paths[worker_id],
                    shared_output_dir=campaign.output_dir,
                    total_instructions=campaign.total_instructions,
                    fim_init_icount=campaign.fim_init_icount,
                    golden_key=campaign.run_context.golden_key,
                    allow_stale=bool(campaign.run_context.allow_stale),
                    dispatch=dispatch,
                )
                futures.append(pool.submit(worker.run))

            # save_partial() reads campaign.results on Ctrl-C.
            campaign.results = []
            done = 0
            try:
                while True:
                    try:
                        item = collector._q.get(timeout=0.5)
                    except queue.Empty:
                        if collector.cancel.is_set():
                            dispatch.close()
                        if all(f.done() for f in futures) and collector._q.empty():
                            break
                        continue
                    if collector.cancel.is_set():
                        dispatch.close()
                    if isinstance(item, tuple) and item[0] == "error":
                        _, injection_id, error = item
                        self.logger.warning(
                            f"Worker error for injection {injection_id}: {error}")
                        if injection_id - 1 in results:
                            continue
                        item = campaign._create_error_result(
                            injection_id, str(error), outcome="infrastructure_failure")
                    index = item.injection_id - 1
                    if index in results:
                        continue
                    results[index] = item
                    campaign.results.append(item)
                    sampler.record(index, item)
                    done += 1
                    if done % 50 == 0:
                        self.logger.info(f"Progress: {done} done, next checkpoint "
                                         f"{sampler.next_checkpoint()} of cap {len(faultlist)}")
                    if sampler.stopped:
                        dispatch.close()
                    dispatch.wake()
            except BaseException:
                # Ctrl-C or a failure here: hand out nothing more, so leaving
                # the pool waits only for the injections already running
                # instead of the rest of the cap.
                dispatch.close()
                raise

        for f in futures:
            exc = f.exception()
            if exc:
                self.logger.error(f"Worker raised: {exc}")
        collector.raise_fatal()
        if not sampler.stopped:
            sampler.finish(WORKERS_FAILED)
            self.logger.error("sampling: every worker exited before the stop; the "
                              "estimate covers the contiguous prefix %d", sampler.stop_index)
        return list(results.values())

    @staticmethod
    def _partition(lst: list, n: int) -> List[list]:
        """Split lst into n roughly-equal slices."""
        k, rem = divmod(len(lst), n)
        slices, i = [], 0
        for chunk in range(n):
            size = k + (1 if chunk < rem else 0)
            slices.append(lst[i:i + size])
            i += size
        return slices


# ---------------------------------------------------------------------------
# Worker with shared state injection
# ---------------------------------------------------------------------------

class _WorkerWithSharedState(InjectionWorker):
    """
    InjectionWorker that inherits shared state from the main campaign:
      - output_dir (all workers write into the same results folder)
      - total_instructions / fim_init_icount (from golden trace.json)

    We inject these after campaign instantiation but before setup() so that
    setup() uses the correct output directory and icount values.
    """

    def __init__(self, *args,
                 shared_output_dir: str,
                 total_instructions: int,
                 fim_init_icount: int,
                 golden_key: Optional[str] = None,
                 allow_stale: bool = False,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self.golden_key = golden_key
        self.allow_stale = allow_stale
        self.shared_output_dir = shared_output_dir
        self.total_instructions = total_instructions
        self.fim_init_icount = fim_init_icount

    def _build_campaign(self) -> "BaseCampaign":
        campaign = super()._build_campaign()

        # After build, before setup - inject shared state
        # output_dir: workers write into the SAME campaign dir so results merge
        campaign._shared_output_dir = self.shared_output_dir
        # The Golden the main campaign planned against: a worker whose own
        # resolution differs refuses before it injects.
        if self.golden_key:
            campaign.run_context.expected_golden_key = self.golden_key
        if self.allow_stale:
            campaign.run_context.allow_stale = True

        # Instruction counts are NOT pre-populated here. Pre-populating made
        # setup() skip trace.json entirely, so a worker never saw
        # window_hits or golden_execution_time: timeout: auto fell to the
        # flat floor and breakpoint retries lost their per-PC trip counts.
        # Each worker reads the same trace.json the main campaign read.

        return campaign


# ---------------------------------------------------------------------------
# Queue dispatch for sampled campaigns
# ---------------------------------------------------------------------------

class SampledDispatch:
    """Hands out faultlist entries in index order, at most one batch past
    the controller's next checkpoint, and none once it has stopped."""

    def __init__(self, faultlist: List["FaultSpec"], sampler):
        self._faultlist = faultlist
        self._sampler = sampler
        self._next = 0
        self._closed = False
        self._cv = threading.Condition()

    def take(self) -> Optional["FaultSpec"]:
        with self._cv:
            while True:
                if (self._closed or self._sampler.stopped
                        or self._next >= len(self._faultlist)):
                    return None
                if self._next < self._sampler.allowed_upto():
                    spec = self._faultlist[self._next]
                    self._next += 1
                    return spec
                self._cv.wait(timeout=0.5)

    def wake(self) -> None:
        with self._cv:
            self._cv.notify_all()

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()


class _SampledWorker(_WorkerWithSharedState):
    """A worker that pulls its next entry from a SampledDispatch."""

    def __init__(self, *args, dispatch: SampledDispatch, **kwargs):
        super().__init__(*args, **kwargs)
        self.dispatch = dispatch

    def _run_faults(self, campaign: "BaseCampaign") -> None:
        while True:
            spec = self.dispatch.take()
            if spec is None:
                return
            self.fault_specs = [spec]
            super()._run_faults(campaign)
