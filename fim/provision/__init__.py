# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server Provisioning: `hfim server install` and `hfim server update`.

hfim orchestrates, hfim-server supplies the content. This package
selects the exact hfim and hfim-server pair, stages Server Releases
beside the active one, drains before every Release
Switch, rolls back on a failed Health Check, keeps the Server Lock, and
reports the installation in `hfim doctor`. It never imports hfim-server
and never names one of its files: every unit, script and compose file
comes from the Server Package Manifest.

No client command imports this package.
"""

from typing import List, Optional

# Exit codes of `hfim server install` and `update`.
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_PREREQUISITES = 3
EXIT_ROLLED_BACK = 4
EXIT_DRAIN_TIMEOUT = 5


class Refused(Exception):
    """A provisioning command stops, with its reason, its fix and an exit code.

    Raised before a change whenever a command is refused before any
    change; the Provisioner turns it into the printed reason and the code.
    """

    def __init__(self, reason: str, fix: Optional[str] = None,
                 code: int = EXIT_REFUSED, items: Optional[List[str]] = None):
        super().__init__(reason)
        self.reason = reason
        self.fix = fix
        self.code = code
        self.items = list(items or [])

    def lines(self) -> List[str]:
        out = [f"refused: {self.reason}"]
        out += [f"  - {item}" for item in self.items]
        if self.fix:
            out.append(f"fix: {self.fix}")
        return out
