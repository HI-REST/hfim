# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""How long a simulator or GDB process may take to come up.

A start-up is waited for by its own readiness signal (GDB's first MI
record, QEMU's QMP greeting), never for a fixed time. This budget only
bounds a start that never comes. It is generous on purpose: under the
docker form every start goes through the Docker daemon, and on a loaded
host `docker run` alone was measured at 7 to 22 s (2026-12-11, 140 hfim
containers on one host). A start that fails reports at once (the process
exits, GDB answers ^error), so a long budget costs nothing on a real
failure; it only stops a slow start from being lost as an
infrastructure_failure.
"""

import os
from typing import Mapping, Optional

DEFAULT_STARTUP_TIMEOUT = 180.0  # seconds


def startup_timeout(environ: Optional[Mapping[str, str]] = None) -> float:
    """HFIM_STARTUP_TIMEOUT, else 180: the seconds a GDB or QEMU start may
    take before it counts as failed (process wiring, changes no result)."""
    environ = os.environ if environ is None else environ
    raw = environ.get("HFIM_STARTUP_TIMEOUT")
    if raw is None or raw == "":
        return DEFAULT_STARTUP_TIMEOUT
    value = float(raw)
    if value <= 0:
        raise ValueError(f"HFIM_STARTUP_TIMEOUT must be positive, got {raw!r}")
    return value
