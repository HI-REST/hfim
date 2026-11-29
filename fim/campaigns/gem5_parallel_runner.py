# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
gem5 parallel campaign runner.

Distributes fault injections across N independent gem5 subprocesses
using ProcessPoolExecutor. Each worker is stateless: it constructs a
fresh GEM5Controller, runs one injection, returns the result.

Built on the Gem5SimulatorController interface:

  - Workers receive the Gem5Launch the campaign's
    Gem5SimulatorController was set up with plus a
    single FaultSpec, and build GEM5Controller from it, so a worker
    launches gem5 exactly as the sequential path does.
  - Per-injection output_dir is {campaign_root}/injection_NNNN, matching
    the sequential path.
  - Workers pass state_dump=bool(observable_vars), fim_init_addr,
    fim_exit_addr so the harvest pipeline still gets the same
    artefacts as the sequential loop.
  - Result is ordered by injection_id (not completion order) so
    injections.csv is byte-identical across worker counts.

gem5 parallelism is embarrassingly parallel: each injection is an
independent gem5 subprocess, the golden checkpoint is read-only, and
no shared sockets / port allocation. ProcessPoolExecutor (not Thread)
because gem5 runs are CPU-bound subprocess launches.
"""

from __future__ import annotations

import logging
import os
import signal
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fim.core.gem5_controller import FaultSpec, GEM5Controller
from fim.core.gem5_launch import Gem5Launch
from fim.core.simulator_controller import InjectionRun

logger = logging.getLogger("fim.gem5_parallel")


@dataclass
class WorkerSpec:
    """Serializable injection specification handed to a worker process.

    ProcessPoolExecutor pickles all arguments, so this must be a plain
    dataclass with only picklable fields.
    """

    injection_id: int
    fault_spec: FaultSpec
    benchmark_elf: str
    checkpoint_dir: str
    output_dir: str
    timeout: int
    state_dump: bool
    observable_vars: Optional[str]
    fim_init_addr: int
    fim_exit_addr: int
    # Everything GEM5Controller is constructed with: the campaign's launch.
    launch: Gem5Launch
    # The campaign's injection settings, the run_injection keywords the
    # sequential path passes (Gem5SimulatorController.injection_settings).
    settings: Dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkerResult:
    """Result of one worker's gem5 run, with injection_id for ordering."""

    injection_id: int
    run: InjectionRun


def _worker_init() -> None:
    """Ignore SIGINT in workers; the parent handles KeyboardInterrupt."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def controller_for(spec: WorkerSpec) -> GEM5Controller:
    """The GEM5Controller a worker runs its injection with: the campaign's
    launch values, with this injection's timeout."""
    return GEM5Controller(**spec.launch.controller_kwargs(timeout_seconds=spec.timeout))


def _run_one(spec: WorkerSpec) -> WorkerResult:
    """Worker entry point: construct a fresh controller, run one injection."""
    controller = controller_for(spec)
    run = controller.run_injection(
        benchmark_elf=spec.benchmark_elf,
        checkpoint_dir=spec.checkpoint_dir,
        fault_spec=spec.fault_spec,
        output_dir=spec.output_dir,
        timeout=spec.timeout,
        state_dump=spec.state_dump,
        observable_vars=spec.observable_vars,
        fim_init_addr=spec.fim_init_addr,
        fim_exit_addr=spec.fim_exit_addr,
        **spec.settings,
    )
    return WorkerResult(injection_id=spec.injection_id, run=run)


class GEM5ParallelExecutor:
    """Run gem5 injections in parallel via ProcessPoolExecutor."""

    def __init__(self, num_workers: int = 4, _use_threads: bool = False):
        if num_workers < 1:
            raise ValueError("num_workers must be >= 1")
        self.num_workers = num_workers
        self._use_threads = _use_threads

    def run(self, specs: List[WorkerSpec]) -> List[WorkerResult]:
        """Run all worker specs in parallel; return results ordered by injection_id."""
        total = len(specs)
        n = min(self.num_workers, total) if total > 0 else 1
        logger.info(
            "gem5 parallel execution: %d injections across %d workers",
            total, n,
        )

        Pool = ThreadPoolExecutor if self._use_threads else ProcessPoolExecutor
        pool_kwargs: Dict = {"max_workers": n}
        if not self._use_threads:
            pool_kwargs["initializer"] = _worker_init

        results: List[WorkerResult] = []
        done = 0
        try:
            with Pool(**pool_kwargs) as pool:
                future_to_id: Dict[Future, int] = {}
                for spec in specs:
                    fut = pool.submit(_run_one, spec)
                    future_to_id[fut] = spec.injection_id
                for fut in as_completed(future_to_id):
                    injection_id = future_to_id[fut]
                    try:
                        results.append(fut.result())
                    except Exception as exc:
                        logger.error("Injection %d failed: %s", injection_id, exc)
                        # A worker exception is a harness
                        # failure, not a simulated crash. No fault was
                        # written, so it must not count against the crash
                        # tally - mark it with the classifier's
                        # infrastructure-failure marker.
                        results.append(WorkerResult(
                            injection_id=injection_id,
                            run=InjectionRun(
                                output="",
                                exit_code=None,
                                timed_out=False,
                                crashed=False,
                                execution_time=0.0,
                                error_message=(
                                    "infrastructure failure: worker "
                                    f"exception: {exc}"),
                            ),
                        ))
                    done += 1
                    if done == total or done % max(1, total // 20) == 0:
                        logger.info("Progress: %d/%d completed", done, total)
        except KeyboardInterrupt:
            logger.warning("Interrupt: shutting down workers")
            raise

        # Sort by injection_id so injections.csv is byte-identical
        # across worker counts.
        results.sort(key=lambda r: r.injection_id)
        logger.info("gem5 parallel run complete: %d/%d", len(results), total)
        return results


def build_worker_spec(
    *,
    injection_id: int,
    fault_spec: FaultSpec,
    launch: Gem5Launch,
    benchmark_elf: str,
    checkpoint_dir: str,
    timeout: int,
    campaign_output_dir: str,
    state_dump: bool,
    observable_vars: Optional[str],
    fim_init_addr: int,
    fim_exit_addr: int,
    settings: Optional[Dict[str, Any]] = None,
) -> WorkerSpec:
    """Translate one campaign step into a WorkerSpec.

    Centralised so the campaign loop and tests stay in sync.
    """
    return WorkerSpec(
        injection_id=injection_id,
        fault_spec=fault_spec,
        benchmark_elf=benchmark_elf,
        checkpoint_dir=checkpoint_dir,
        output_dir=os.path.join(campaign_output_dir, f"injection_{injection_id:04d}"),
        timeout=int(timeout),
        state_dump=state_dump,
        observable_vars=observable_vars,
        fim_init_addr=int(fim_init_addr or 0),
        fim_exit_addr=int(fim_exit_addr or 0),
        launch=launch,
        settings=dict(settings or {}),
    )
