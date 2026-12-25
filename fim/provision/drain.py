# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Drain: no Release Switch under a running Submission.

A drain marker `/etc/hfim/drain/<account>` makes the Gateway refuse new
Submissions (503 server_draining). The drain
then waits for Idle up to `drain_minutes` (0 means no limit). At the limit
it lifts the markers, changes nothing and the command exits 5. `--force`
cancels every Submission that is not terminal and prints each id.
"""

from __future__ import annotations

from typing import Callable, Iterable, List

from fim.provision import EXIT_DRAIN_TIMEOUT, Refused
from fim.provision.plan import DRAIN_DIR
from fim.provision.probe import ProbeError

POLL_SECONDS = 10.0


def marker(account: str) -> str:
    return f"{DRAIN_DIR}/{account}"


class DrainCoordinator:
    def __init__(self, privilege, probe, clock, drain_minutes: int, force: bool,
                 out: Callable[[str], None] = print):
        self.privilege = privilege
        self.probe = probe
        self.clock = clock
        self.limit = drain_minutes * 60.0
        self.force = force
        self.out = out
        self.drained: List[str] = []

    def check_unfetched(self, accounts: Iterable[str], why: str) -> None:
        """Refuse without --force when an affected account holds a Submission
        that its Member did not fetch."""
        held = []
        for account in accounts:
            try:
                held += [f"{sid} (account {account})" for sid in self.probe.health(account).unfetched]
            except ProbeError as exc:
                if not self.force:
                    raise Refused(f"cannot check unfetched results for {account}: {exc}",
                                  fix="restore the gateway and retry") from exc
                self.out(f"unfetched results for {account} are unknown (--force)")
        if held and not self.force:
            raise Refused(f"{why}, and these Submissions were not fetched by their "
                          "Member; they would stay in a Ledger the Member can no "
                          "longer reach", items=held,
                          fix="ask the Members to fetch them, or run again with --force")
        for item in held:
            self.out(f"left in its Ledger (--force): {item}")

    def start(self, accounts: Iterable[str]) -> None:
        accounts = sorted(set(accounts))
        if not accounts:
            return
        self.privilege.mkdir(DRAIN_DIR)
        for account in accounts:
            self.privilege.write(marker(account), b"draining for hfim server\n")
            self.drained.append(account)
        self.out(f"draining {', '.join(accounts)}: new Submissions are refused "
                 "with 503 server_draining")

    def wait_idle(self, *, worker_stopped=None) -> None:
        start = self.clock.now()
        waiting = list(self.drained)
        if self.force:
            for account in waiting:
                try:
                    done = self.probe.cancel(account)
                except ProbeError as exc:
                    done = getattr(exc, "done", [])
                    self.out(f"not every Submission of {account} was cancelled: {exc}")
                for sid in done:
                    self.out(f"cancelled Submission {sid} (account {account})")
        while waiting:
            still = []
            for account in waiting:
                try:
                    health = self.probe.health(account)
                    if not health.draining:
                        raise Refused(f"gateway for {account} has not acknowledged its drain marker",
                                      fix="check the gateway's drain directory before retrying")
                    idle = health.idle
                except ProbeError as exc:
                    if not (self.force and worker_stopped and worker_stopped(account)):
                        raise Refused(f"cannot confirm {account} is idle: {exc}",
                                      fix="restore the gateway and retry; for controlled recovery, "
                                          "stop the worker before retrying with --force") from exc
                    self.out(f"worker for {account} is stopped; continuing explicit recovery")
                    continue
                if idle:
                    self.out(f"{account} is Idle")
                else:
                    still.append(account)
            waiting = still
            if not waiting:
                return
            if self.limit and self.clock.now() - start >= self.limit:
                self.lift()
                raise Refused(
                    f"the drain time limit ({int(self.limit // 60)} min) was reached "
                    f"while {', '.join(waiting)} still had Jobs; nothing was changed "
                    "and new Submissions are accepted again",
                    fix="run again later, raise drain_minutes in /etc/hfim/server.yaml, "
                        "or pass --force to cancel the running Submissions",
                    code=EXIT_DRAIN_TIMEOUT)
            self.clock.sleep(POLL_SECONDS)

    def lift(self) -> None:
        for account in self.drained:
            self.privilege.remove(marker(account))
        self.drained = []

    def lift_leftover(self) -> None:
        """Remove the markers of a command that was killed while it drained.
        Only under the machine lock, with no release switch to recover: then
        no other command is draining, and nothing else would remove them."""
        directory = self.privilege.path(DRAIN_DIR)
        for name in sorted(p.name for p in directory.iterdir()) if directory.is_dir() else []:
            if name not in self.drained:
                self.privilege.remove(marker(name))
                self.out(f"{name} accepts Submissions again: a command that stopped had "
                         "left it drained")
