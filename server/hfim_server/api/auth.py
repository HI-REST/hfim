# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""SO_PEERCRED authentication for the FIM gateway.

The gateway listens on a Unix domain socket. The kernel hands us the
connecting peer's credentials over that socket; we read its UID, map it to
a username, and require it to look like a FIM account (fim-<name>). The
authenticated identity is <name>. No tokens, no passwords -- the OS account
the SSH session already authenticated IS the identity.
"""
import os
import pwd
import socket
import struct

from fastapi import HTTPException, Request


def _peer_uid_from_socket(sock: socket.socket) -> int:
    """Read the connecting peer's UID via SO_PEERCRED (Linux struct ucred)."""
    creds = sock.getsockopt(
        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
    )
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def username_for_uid(uid: int) -> str:
    """Map a UID to a FIM username, stripping the fim- prefix.

    Raises HTTPException(403) if the account is not a FIM user.
    """
    name = pwd.getpwuid(uid).pw_name
    if not name.startswith("fim-"):
        raise HTTPException(status_code=403, detail="not a FIM user")
    return name[len("fim-"):]


def peer_user(request: Request) -> str:
    """FastAPI dependency: authenticated FIM username for this request.

    Resolves the connecting Unix peer's UID off the request's transport
    socket and maps it to <name> (from fim-<name>).
    """
    transport = request.scope.get("transport")
    sock = None
    if transport is not None:
        sock = transport.get_extra_info("socket")
    if sock is None:
        # Uvicorn exposes the socket via the ASGI extensions on some
        # versions; fall back to the connection's underlying socket.
        sock = request.scope.get("extensions", {}).get("socket")
    if sock is None:
        raise HTTPException(status_code=403, detail="no peer socket")
    uid = _peer_uid_from_socket(sock)
    return username_for_uid(uid)


# -- The peer check of the Access Policy -----------------------------------
#
# `hfim server install` writes FIM_PEER_CHECK into the account env file:
#   uid    Account Isolation: only the account uid (FIM_ACCOUNT_UID) and root
#          may talk to this Gateway. The uid comes from the env file, not from
#          the passwd file, which a container does not have.
#   group  Identity Check without Account Isolation: the socket is 660 with
#          the group fim-users, so the kernel already refused everyone else.
#   none   no Identity Check: any local uid.
# Unset: no check at connect.
#
# Root is accepted in "uid" mode: it already owns every file of the account,
# and `hfim server update --force` cancels through this socket.

_REFUSAL = (b"HTTP/1.1 403 Forbidden\r\nContent-Type: application/json\r\n"
            b"Connection: close\r\nContent-Length: %d\r\n\r\n%s")


def allowed_uids_from_env():
    """The peer uids a Gateway accepts, or None when any peer is accepted."""
    if os.environ.get("FIM_PEER_CHECK", "").strip() != "uid":
        return None
    raw = os.environ.get("FIM_ACCOUNT_UID", "").strip()
    return {0, int(raw)} if raw.isdigit() else {0}


class PeerCheckingSocket(socket.socket):
    """A listening Unix socket that closes a connection whose peer uid is not
    allowed, before any request is read. asyncio calls accept() on the object
    it was given, so the check covers every route."""

    allowed = None

    def accept(self):
        conn, addr = super().accept()
        if self.allowed is None:
            return conn, addr
        try:
            uid = _peer_uid_from_socket(conn)
        except OSError:
            uid = -1
        if uid in self.allowed:
            return conn, addr
        body = (b'{"status": 403, "code": "peer_refused", "message": '
                b'"this socket belongs to another Server Account"}')
        try:
            conn.settimeout(1.0)
            conn.sendall(_REFUSAL % (len(body), body))
        except OSError:
            pass
        conn.close()
        # Nothing to hand to the server for this readiness event.
        raise BlockingIOError
