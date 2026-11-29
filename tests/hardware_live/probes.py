# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The installed probe package a live test runs through.

Found before a test points HFIM_HOME at its own directory, in the registry
`hfim probe install` fills; None when it is not installed, so the test
skips.
"""

from typing import Optional


def installed_probe(ref: str) -> Optional[str]:
    """The package directory of probe `ref` (name@version), or None."""
    from fim.core.simulator_manifest import SimulatorManifestError, find_manifest, parse_ref
    try:
        return str(find_manifest(*parse_ref(ref), kind="probe").parent)
    except SimulatorManifestError:
        return None
