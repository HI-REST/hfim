# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Follower: Attach to a Submission. Prints its events as a local run
prints its log, keeps the EventCursor, and reconnects when the route drops.

Events (server-sent, each with an increasing `id`):
    log       {"line": "..."}                          printed as is
    progress  {"campaign_id", "completed", "total", "outcomes": {...}}
    state     {"state", "campaign_id" (optional)}
    end       {"state", "campaigns": {cid: {"state", "exit_code"}}}   terminal

On a broken stream the Transport is closed and opened again, the
Credential asked again, and the stream resumed with Last-Event-ID, with a
growing wait (1 s, 2 s, 4 s, up to 30 s) for 10 minutes by default. Then
the command stops with 75 and prints the attach command. An event or a
keep-alive of the Server ends the 10 minutes: a long run that prints
nothing is not a lost route. Ctrl-C ends the
Attach and never cancels.
"""
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

import httpx

from .access import CredentialError, RouteError
from .api import KEEPALIVE, ApiError, Event, Unauthorized

EXIT_LOST = 75
EXIT_INTERRUPTED = 130
BUDGET_SECONDS = 600.0
MAX_WAIT = 30.0


class _StreamEnded(Exception):
    pass


@dataclass
class AttachOutcome:
    ending: str                    # ended, lost, interrupted
    state: Optional[str] = None
    campaigns: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        if self.ending == "lost":
            return EXIT_LOST
        if self.ending == "interrupted":
            return EXIT_INTERRUPTED
        if self.state == "succeeded":
            return 0
        for c in self.campaigns.values():
            code = c.get("exit_code")
            if c.get("state") != "succeeded":
                return int(code) if code else 1
        return 1


class Follower:
    def __init__(self, conn, journal, *, out: Callable[[str], None] = print,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 budget: float = BUDGET_SECONDS, save_every: int = 50):
        self.conn, self.journal, self.out = conn, journal, out
        self._sleep, self._now = sleep, monotonic
        self.budget, self.save_every = budget, save_every

    def _print(self, ev: Event) -> None:
        d = ev.data if isinstance(ev.data, dict) else {}
        if ev.event == "log":
            self.out(str(d.get("line", ev.data)))
        elif ev.event == "progress":
            outcomes = ", ".join(f"{k} {v}" for k, v in sorted((d.get("outcomes") or {}).items()))
            self.out(f"[{d.get('campaign_id', '?')}] {d.get('completed', '?')}/{d.get('total', '?')}"
                     + (f"  {outcomes}" if outcomes else ""))
        elif ev.event == "state":
            who = d.get("campaign_id") or "submission"
            self.out(f"[{who}] {d.get('state')}")
        elif ev.event == "end":
            self.out(f"submission {d.get('state')}")

    def attach(self, sub) -> AttachOutcome:
        sid = sub.submission_id
        lost_at: Optional[float] = None
        delay = 1.0
        seen = 0
        while True:
            try:
                api = self.conn.api()
                if lost_at is not None:
                    self.out(f"{sid}: attached again after event {sub.cursor}")
                for ev in api.events(sid, sub.cursor, keepalives=True):
                    # An event at or before the cursor was seen already;
                    # the end is the exception: a Server answers an attach
                    # after the end with that end again.
                    if (ev.id is not None and sub.cursor is not None and ev.id <= sub.cursor
                            and ev.event != "end"):
                        continue
                    if lost_at is not None:
                        lost_at, delay = None, 1.0
                    if ev.event == KEEPALIVE:
                        continue
                    self._print(ev)
                    if ev.id is not None:
                        sub.cursor = ev.id
                    d = ev.data if isinstance(ev.data, dict) else {}
                    if ev.event == "state" and not d.get("campaign_id") and d.get("state"):
                        sub.state = d["state"]
                    if ev.event == "state" and d.get("campaign_id"):
                        for c in sub.campaigns:
                            if c.campaign_id == d["campaign_id"]:
                                c.state = d.get("state") or c.state
                    seen += 1
                    if seen % self.save_every == 0:
                        self.journal.save(sub)
                    if ev.event == "end":
                        sub.state = d.get("state") or "failed"
                        campaigns = d.get("campaigns") or {}
                        for c in sub.campaigns:
                            got = campaigns.get(c.campaign_id) or {}
                            c.state = got.get("state", c.state)
                            c.exit_code = got.get("exit_code", c.exit_code)
                        self.journal.save(sub)
                        return AttachOutcome("ended", sub.state, campaigns)
                raise _StreamEnded("the event stream ended without its end event")
            except KeyboardInterrupt:
                self.journal.save(sub)
                self.out(f"\ndetached; {sid} keeps running on {sub.server}.\n"
                         f"  hfim runs attach {sid}    # follow it again\n"
                         f"  hfim runs cancel {sid}    # stop it")
                return AttachOutcome("interrupted", sub.state)
            except (Unauthorized, CredentialError):
                self.journal.save(sub)
                raise
            except ApiError as e:
                if e.status < 500:
                    self.journal.save(sub)
                    raise
                problem: Exception = e
            except (httpx.TransportError, RouteError, _StreamEnded) as e:
                problem = e
            self.journal.save(sub)
            self.conn.close()
            now = self._now()
            if lost_at is None:
                lost_at = now
                self.out(f"{sid}: lost the route after event {sub.cursor} "
                         f"({problem.__class__.__name__}); reconnecting")
            if now - lost_at >= self.budget:
                self.out(f"{sid}: no route for {int(self.budget)} s. The Submission keeps "
                         f"running on {sub.server}.\n  hfim runs attach {sid}")
                return AttachOutcome("lost", sub.state)
            try:
                self._sleep(delay)
            except KeyboardInterrupt:
                self.out(f"\ndetached; {sid} keeps running on {sub.server}.\n"
                         f"  hfim runs attach {sid}")
                return AttachOutcome("interrupted", sub.state)
            delay = min(delay * 2, MAX_WAIT)
