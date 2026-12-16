# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Run the FIM gateway on a Unix domain socket.

    python3 -P -m hfim_server.api

Listens on FIM_SOCKET_PATH (default /run/fim/api.sock), not a TCP port, so
auth is SO_PEERCRED and nothing is reachable off-box.

The socket is made here, not by uvicorn, so that its mode and group follow
the Access Policy (FIM_SOCKET_MODE, FIM_SOCKET_GID from the account env file)
and so that a peer the policy refuses is closed at connect (FIM_PEER_CHECK,
see auth.py). The docker Server Form starts the Gateway this way.
"""
import os
import socket

import uvicorn

from hfim_server.api.auth import PeerCheckingSocket, _peer_uid_from_socket, allowed_uids_from_env
from hfim_server.api.server import app

# Seconds a connection may stay idle. It must be much longer than the 5 s a
# client keeps one. When both are equal, a request sent over a slow or stalled
# link arrives on a connection the Gateway has just closed, and the client
# reports a dropped route. The peer check limits who can hold a connection.
IDLE_CONNECTION_S = 600


def peer_protocol():
    """The HTTP protocol of uvicorn with the socket peer's uid as the ASGI
    scope's `client` ("peer-uid", uid): the Server Identity of Server API v1
    (hfim_server.v1.identity) reads it there."""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class PeerH11Protocol(H11Protocol):
        def connection_made(self, transport):
            super().connection_made(transport)
            sock = transport.get_extra_info("socket")
            try:
                self.client = ("peer-uid", _peer_uid_from_socket(sock))
            except (OSError, AttributeError, TypeError):
                pass
    return PeerH11Protocol


def bind_socket(sock_path: str) -> socket.socket:
    # Clean up a stale socket from a crashed previous run.
    if os.path.exists(sock_path):
        try:
            os.unlink(sock_path)
        except OSError:
            pass
    sock = PeerCheckingSocket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.allowed = allowed_uids_from_env()
    sock.bind(sock_path)
    mode = os.environ.get("FIM_SOCKET_MODE", "").strip()
    gid = os.environ.get("FIM_SOCKET_GID", "").strip()
    if gid.isdigit():
        os.chown(sock_path, -1, int(gid))
    os.chmod(sock_path, int(mode, 8) if mode else 0o660)
    return sock


def main() -> None:
    sock_path = os.environ.get("FIM_SOCKET_PATH", "/run/fim/api.sock")
    sock = bind_socket(sock_path)
    server = uvicorn.Server(uvicorn.Config(app, log_level="info", http=peer_protocol(),
                                           timeout_keep_alive=IDLE_CONNECTION_S))
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
