# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Public Endpoint: Server API v1 on a TCP port.

    python3 -P -m hfim_server.endpoint

It checks the Access Token of each request, then passes the request to the
Gateway socket of the token's Member, and the answer back, streaming both
ways (an event stream stays open). It runs as root only to reach the
account sockets, which no other account can open.

Configuration (the env file `hfim server install` writes from the Server
Plan's Access Policy):

    FIM_ACCESS_PORT       host:port to bind (access.port)
    FIM_ACCESS_ACCOUNTS   1 with Account Isolation: each Member has a socket
    FIM_ACCESS_IDENTITY   1 with Identity Check: a valid token is required
    FIM_DEFAULT_ACCOUNT   the Default Account, without Account Isolation
    FIM_ENDPOINT_TOKENS   the hashed tokens (hfim_server.tokens)
    FIM_ENDPOINT_CERT, FIM_ENDPOINT_KEY   TLS, when both files exist

Without Identity Check every request goes to the Default Account, and a
non-loopback address prints one warning.
"""
import ipaddress
import json
import os
import sys
from typing import Dict, Optional, Tuple

from hfim_server import tokens

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
       "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
STRIP = {"authorization", "x-hfim-member", "x-hfim-entry"}
# As in the Gateway (hfim_server.api), much longer than the 5 s a client keeps
# an idle connection, but shorter than there: anyone can connect to this port.
IDLE_CONNECTION_S = 75


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes")


def _problem(status: int, code: str, message: str, fix: str = "") -> Tuple[int, bytes]:
    body = {"type": "about:blank", "status": status, "code": code, "message": message}
    if fix:
        body["fix"] = fix
    return status, json.dumps(body).encode()


class Policy:
    def __init__(self):
        self.accounts = _flag("FIM_ACCESS_ACCOUNTS", False)
        self.identity = _flag("FIM_ACCESS_IDENTITY", True)
        self.default = os.environ.get("FIM_DEFAULT_ACCOUNT", "").strip()
        self.token_file = tokens.path()
        self._tokens, self._mtime = [], None

    def _load(self):
        try:
            mtime = os.stat(self.token_file).st_mtime_ns
        except OSError:
            mtime = None
        if mtime != self._mtime:
            self._tokens, self._mtime = tokens.load(self.token_file), mtime
        return self._tokens

    def route(self, authorization: Optional[str]):
        """(socket path, Member) or a refusal (status, body)."""
        member = None
        if authorization and authorization.startswith("Bearer "):
            member = tokens.member_of(authorization[7:].strip(), self._load())
        if self.identity and member is None:
            return None, _problem(401, "unauthorized",
                                  "no valid Access Token" if authorization else
                                  "this Server asks for an Access Token",
                                  "hfim remote login <your name for this Server>")
        if self.accounts:
            account = member
        else:
            account = self.default
            member = member or self.default
        if not account:
            return None, _problem(503, "no_account", "the Public Endpoint knows no account "
                                  "to pass this request to")
        return (f"/run/fim-{account}/api.sock", member), None


# What a client on another machine may ask: Server API v1 (hfim_server.v1.api).
# The other paths of a Gateway (its health, the campaigns by server path) are
# for processes on this Server.
PUBLIC = ("info", "preflight", "blobs", "workspaces", "submissions", "notify")


def _public(path: str) -> bool:
    parts = path.split("/")
    return parts[:2] == ["", "v1"] and len(parts) > 2 and parts[2] in PUBLIC \
        and not any(p in (".", "..") for p in parts)


def make_app(policy: Optional[Policy] = None):
    import httpx
    policy = policy or Policy()
    clients: Dict[str, "httpx.AsyncClient"] = {}

    def client_for(sock: str) -> "httpx.AsyncClient":
        if sock not in clients:
            clients[sock] = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=sock), base_url="http://gateway",
                timeout=httpx.Timeout(60.0, read=None))
        return clients[sock]

    async def send(send_, status: int, body: bytes, ctype: str = "application/problem+json"):
        await send_({"type": "http.response.start", "status": status,
                     "headers": [(b"content-type", ctype.encode()),
                                 (b"content-length", str(len(body)).encode())]})
        await send_({"type": "http.response.body", "body": body})

    async def app(scope, receive, send_):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send_({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    for c in clients.values():
                        await c.aclose()
                    await send_({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        routed, refusal = policy.route(headers.get("authorization"))
        if refusal is not None:
            status, body = refusal
            return await send(send_, status, body)
        if not _public(scope["path"]):
            return await send(send_, *_problem(404, "not_found", "not a path of Server API v1"))
        sock, member = routed
        out = {k: v for k, v in headers.items()
               if (k not in HOP or k == "content-length") and k not in STRIP}
        out["x-hfim-member"] = member
        out["x-hfim-entry"] = "public_endpoint"

        async def body_iter():
            while True:
                msg = await receive()
                if msg.get("body"):
                    yield msg["body"]
                if not msg.get("more_body"):
                    return
        path = scope.get("raw_path") or scope["path"].encode()
        url = path.decode() + (("?" + scope["query_string"].decode())
                               if scope.get("query_string") else "")
        c = client_for(sock)
        try:
            req = c.build_request(scope["method"], url, headers=out, content=body_iter())
            resp = await c.send(req, stream=True)
        except (httpx.ConnectError, FileNotFoundError, PermissionError) as e:
            status, body = _problem(502, "gateway_unreachable",
                                    f"the Gateway of {member} does not answer: {e}",
                                    "ask the Server administration (hfim doctor)")
            return await send(send_, status, body)
        try:
            await send_({"type": "http.response.start", "status": resp.status_code,
                         "headers": [(k.encode(), v.encode()) for k, v in resp.headers.items()
                                     if k.lower() not in HOP or k.lower() == "content-length"]})
            async for chunk in resp.aiter_raw():
                await send_({"type": "http.response.body", "body": chunk, "more_body": True})
            await send_({"type": "http.response.body", "body": b""})
        finally:
            await resp.aclose()
    return app


def _loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main() -> int:
    import uvicorn
    port = os.environ.get("FIM_ACCESS_PORT", "").strip()
    if not port or ":" not in port:
        print("hfim_server.endpoint: FIM_ACCESS_PORT is not host:port", file=sys.stderr)
        return 2
    host, number = port.rsplit(":", 1)
    policy = Policy()
    if not policy.identity and not _loopback(host):
        print(f"warning: the open port {port} accepts any client that reaches it "
              "(identity: false on a non-loopback address)", file=sys.stderr, flush=True)
    cert = os.environ.get("FIM_ENDPOINT_CERT", "").strip()
    key = os.environ.get("FIM_ENDPOINT_KEY", "").strip()
    tls = {}
    if cert and key and os.path.isfile(cert) and os.path.isfile(key):
        tls = {"ssl_certfile": cert, "ssl_keyfile": key}
    uvicorn.run(make_app(policy), host=host, port=int(number), log_level="info",
                lifespan="on", timeout_keep_alive=IDLE_CONNECTION_S, **tls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
