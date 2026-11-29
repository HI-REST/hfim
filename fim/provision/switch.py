# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Switcher: Release Switch, restart order, Health Check, automatic Rollback.

The Active Release changes only after every enabled account is drained
and Idle. After the switch each account restarts in the
order worker stop, gateway restart, worker start, and each Gateway must
report the new Release Id and a live worker within 60 seconds. When one
does not, the previous release becomes active again, every account
restarts, and the command exits 4 naming the failed account.
"""

from __future__ import annotations

from typing import Callable, List, Optional

from fim.provision import Refused
from fim.provision.probe import ProbeError

HEALTH_SECONDS = 60.0
HEALTH_POLL = 2.0


class Switcher:
    def __init__(self, form, probe, clock, lock, out: Callable[[str], None] = print):
        self.form = form
        self.probe = probe
        self.clock = clock
        self.lock = lock
        self.out = out

    def health(self, accounts: List[str], release_id: str) -> Optional[str]:
        """The first account whose Gateway fails the check, or None."""
        for account in accounts:
            deadline = self.clock.now() + HEALTH_SECONDS
            reason = "no answer"
            while True:
                try:
                    h = self.probe.health(account)
                    if h.release == release_id and h.workers_live >= 1:
                        issues = self.form.release_problems(account, release_id)
                        if not issues:
                            reason = None
                            break
                        reason = ", ".join(issues)
                    else:
                        reason = (f"reports release {h.release} with {h.workers_live} "
                                  f"live worker(s)")
                except ProbeError as exc:
                    reason = str(exc)
                if self.clock.now() >= deadline:
                    break
                self.clock.sleep(HEALTH_POLL)
            if reason:
                self.out(f"Health Check failed for {account}: {reason}")
                return account
            self.out(f"{account}: healthy on {release_id}")
        return None

    def restart(self, accounts: List[str]) -> None:
        for account in accounts:
            self.form.restart_account(account)

    def switch(self, new, accounts: List[str], apply_plan: Callable[[], None],
               health_accounts: List[str]) -> None:
        """The caller checkpoints the old configuration before invoking this method."""
        old = self.lock.release(self.lock.active)
        self.form.switch(new)
        self.lock.data["previous"] = self.lock.active
        self.lock.data["active"] = new.release_id
        self.lock.release(new.release_id)["state"] = "active"
        old["state"] = "previous"
        self.out(f"Release Switch: {old['id']} -> {new.release_id}")
        self.restart(accounts)
        apply_plan()
        failed = self.health(health_accounts, new.release_id)
        if failed:
            raise Refused(f"Health Check failed for account {failed} on {new.release_id}",
                          fix=self.form.log_command(failed, "gateway"))
