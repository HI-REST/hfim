# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""GatewayProbe: ask one Gateway for its state, over the account socket.

`GET /healthz` reports the Release Id, the live workers, the queued and
running Jobs, the drain state and the Submissions that their Member did
not fetch (hfim-server change 5). `--force` cancels each Submission that
/healthz lists as not terminal, through the existing cancel endpoint.
"""

from __future__ import annotations

import http.client
import json
import socket
from urllib.parse import quote
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from fim.provision.plan import account_socket


class ProbeError(Exception):
    pass


class ProbeAccessDenied(ProbeError):
    """This user may not open the account's socket: the socket belongs to
    the account, so only root and the account itself can ask. A vantage,
    not a fault of the Gateway."""


class CancelIncomplete(ProbeError):
    """Some Submissions could not be cancelled; `done` holds the others."""

    def __init__(self, done: List[str], failed: List[str]):
        super().__init__("; ".join(failed))
        self.done = done


@dataclass
class Health:
    release: Optional[str]
    workers_live: int = 0
    queued: int = 0
    running: int = 0
    draining: bool = False
    unfetched: List[str] = field(default_factory=list)
    active: List[str] = field(default_factory=list)   # Submissions not terminal

    @property
    def idle(self) -> bool:
        return self.queued == 0 and self.running == 0 and not self.active


class GatewayProbe:
    def health(self, account: str) -> Health:
        raise NotImplementedError

    def cancel(self, account: str) -> List[str]:
        """Cancel every Submission that is not terminal; return their ids."""
        raise NotImplementedError


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 5.0):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


class SocketProbe(GatewayProbe):
    """`GET /healthz` on /run/fim-<name>/api.sock, as root."""

    def __init__(self, root: str = "/"):
        self.root = root.rstrip("/")

    def _call(self, account: str, method: str, path: str) -> Dict:
        sock = self.root + account_socket(account)
        try:
            conn = _UnixConnection(sock)
            conn.request(method, path)
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
        except PermissionError as exc:
            raise ProbeAccessDenied(f"{sock}: {exc}") from None
        except (OSError, http.client.HTTPException) as exc:
            raise ProbeError(f"{sock}: {exc}") from None
        if resp.status >= 400:
            raise ProbeError(f"{method} {path} on {sock}: HTTP {resp.status}")
        try:
            return json.loads(body or b"{}")
        except ValueError:
            raise ProbeError(f"{method} {path} on {sock}: not JSON") from None

    def health(self, account: str) -> Health:
        d = self._call(account, "GET", "/healthz")
        if not isinstance(d, dict) or any(k in d for k in ("queue_error", "ledger_error")):
            raise ProbeError(f"gateway for {account} could not read its queue or ledger")
        counts = ("workers_live", "queued", "running")
        if (any(type(d.get(k)) is not int or d[k] < 0 for k in counts)
                or type(d.get("draining")) is not bool
                or any(not isinstance(d.get(k), list) or any(not isinstance(s, str) for s in d[k])
                       for k in ("unfetched", "active"))):
            raise ProbeError(f"incomplete or invalid gateway health for {account}")
        return Health(release=d.get("release"), workers_live=d["workers_live"],
                      queued=d["queued"], running=d["running"], draining=d["draining"],
                      unfetched=d["unfetched"], active=d["active"])

    def cancel(self, account: str) -> List[str]:
        """The Submissions that /healthz lists as not terminal, cancelled
        through the existing cancel endpoint as the account's user."""
        done, failed = [], []
        for cid in self.health(account).active:
            path = f"/v1/campaigns/{quote(cid)}/cancel"
            try:
                # Without a user: root cancels for the administration. A
                # Gateway up to hfim 1.26.0 wants the user of a campaign.
                try:
                    self._call(account, "POST", path)
                except ProbeError:
                    self._call(account, "POST", f"{path}?user={quote(account)}")
                done.append(cid)
            except ProbeError as exc:
                failed.append(f"{cid}: {exc}")
        if failed:
            raise CancelIncomplete(done, failed)
        return done
