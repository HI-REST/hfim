# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Run Facts: values HFIM learns while a campaign runs and that no Source
states.

A Run Context holds them beside the configuration, never written into it
over the Settings they were derived from, so "the value of timeout" does
not depend on when it is read and a Recorder never reports an allocated
port or a derived timeout as if a file had said it. The configuration
stays as resolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


def in_parallel_worker() -> bool:
    """FIM_WORKER_INDEX is set: this process is one worker of a parallel
    or distributed run (process wiring, changes no result)."""
    import os
    return os.environ.get("FIM_WORKER_INDEX") is not None


@dataclass
class RunContext:
    # Ports this run listens on: the stated gdb_port / qmp_port, or ports
    # the kernel allocated (a stated 0, or any worker).
    gdb_port: Optional[int] = None
    qmp_port: Optional[int] = None
    # True for a worker (threaded or distributed) and for a stated port 0:
    # each QEMU launch takes new kernel-allocated ports, so no two runs on
    # a host ever share one.
    fresh_ports_per_launch: bool = False
    # The per-injection cap in seconds when the Setting says `timeout: auto`
    # (derived from the Golden's execution time).
    timeout_s: Optional[float] = None
    # The Golden binding: the directory and Record Key this run
    # uses, and the Checkpoint directory when one is restored.
    golden_dir: Optional[str] = None
    golden_key: Optional[str] = None
    checkpoint_dir: Optional[str] = None
    # The stack Envelope a .stack-live campaign draws from (a child of the
    # Golden, like a Checkpoint).
    envelope_dir: Optional[str] = None
    # A worker's private qcow2, and the snapshot a checkpoint restores.
    worker_qcow2: Optional[str] = None
    ckpt_restore_name: Optional[str] = None
    # Lifecycle: respawn the campaign coprocess every N injections (from the
    # checkpoint policy); lifecycle off under fleet or parallel dispatch.
    coprocess_recycle_every: int = 0
    lifecycle_off: bool = False
    # Flags of the invocation, not of the campaign: --allow-stale and the
    # Golden Record Key a job was planned against.
    allow_stale: bool = False
    expected_golden_key: Optional[str] = None
