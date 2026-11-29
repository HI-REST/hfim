# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Who is asking, and what this Server is.

Server Identity. A request reaches the Gateway on its
Unix socket, from one of two peers:

  - the Member's own process (the `peer` Credential, an ssh tunnel): the
    Gateway of an account serves that account, so the Member is the account;
  - the Public Endpoint, which runs as root and has checked an Access Token:
    it names the Member in X-HFIM-Member. The Gateway trusts that header
    only from a root peer; from any other peer it is ignored.

No request carries a `user` parameter for v1. The peer uid comes from the
socket (SO_PEERCRED), which hfim_server.api.__main__ puts in the ASGI
scope's `client` as ("peer-uid", uid).
"""
import os
import re
import socket
from typing import Optional, Tuple

MEMBER_HEADER = "x-hfim-member"
ENTRY_HEADER = "x-hfim-entry"


def account() -> str:
    return os.environ.get("FIM_QUEUE_NS", "").strip() or "default"


def peer_uid(scope) -> Optional[int]:
    client = scope.get("client")
    if client and len(client) == 2 and client[0] == "peer-uid":
        try:
            return int(client[1])
        except (TypeError, ValueError):
            return None
    return None


def member_and_entry(scope, headers) -> Tuple[str, str]:
    """(Server Identity, entry point). The entry point is the Provenance
    `transport` value of a campaign: `public_endpoint` or `socket`."""
    uid = peer_uid(scope)
    named = (headers.get(MEMBER_HEADER) or "").strip()
    if uid == 0 and named and re.match(r"^[a-z][a-z0-9]{1,30}$", named):
        isolated = os.environ.get("FIM_PEER_CHECK", "").strip() == "uid"
        # With Account Isolation the Public Endpoint routes each token to
        # its own account's socket, so the name is this account.
        return (account() if isolated else named), "public_endpoint"
    return account(), "socket"


def server_name() -> str:
    """The name the Server gives itself in the Provenance of its campaigns
    (`machine`). FIM_SERVER_NAME, else the host name. A Member's name for
    the Server (the Server Entry) is personal and never sent."""
    return os.environ.get("FIM_SERVER_NAME", "").strip() or socket.gethostname()


def core_identity() -> str:
    """The Core Identity of the hfim this Server runs. A docker
    release carries it in its Release Id (`core-<identity>+server-...`),
    because the image installs hfim from a wheel, which has no
    checkout to hash. A native release carries it in the name of its venv
    (/opt/hfim/releases/<Release Id>/venv), for the same reason: pip installs
    hfim into the release, so the release has no checkout either.
    Without a Release Id the Server asks hfim."""
    explicit = os.environ.get("FIM_CORE_IDENTITY", "").strip()
    if explicit:
        return explicit
    release = os.environ.get("FIM_RELEASE", "").strip()
    if not release:
        from hfim_server.api.server import _release
        release = _release() or ""
    m = re.match(r"^core-(.+?)\+server-", release)
    if m:
        return m.group(1)
    from fim.remote.preflight import core_identity as local
    return local()


def worker_count() -> int:
    try:
        return max(1, int(os.environ.get("FIM_WORKER_COUNT", "1") or 1))
    except ValueError:
        return 1


def host_cores() -> int:
    return os.cpu_count() or 1


def concurrency_cap(harts: int) -> int:
    """floor(min(host cores, account workers) / Harts per Injection), at
    least 1. hfim computes it."""
    from fim.utils.board import concurrency_cap as cap
    return cap(host_cores(), worker_count(), harts)
