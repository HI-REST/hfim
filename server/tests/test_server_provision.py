# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What `hfim server install|update` needs from the gateway: /healthz with
the release and the queue, the drain marker, cancel of a queued campaign, the
peer check of the Access Policy, the socket mode, and the managed Redis
configuration. The live proof is tests/provision/live of this repo (docker
form)."""
import hashlib
import os
import socket
import stat
import sys

import pytest

pytest.importorskip("fastapi")
import fakeredis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from hfim_server import redis_acl  # noqa: E402
from hfim_server.api.db import Ledger  # noqa: E402
from hfim_server.worker.agent import WorkerAgent  # noqa: E402


def test_healthz_reports_release_and_drain(tmp_path, monkeypatch):
    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_RELEASE", "core-1.11.12+server-1.2.0+image")
    monkeypatch.setenv("FIM_QUEUE_NS", "ana")
    monkeypatch.setenv("FIM_DRAIN_DIR", str(tmp_path))
    monkeypatch.setattr(server, "QUEUE", fakeredis.FakeStrictRedis())
    client = TestClient(server.app)
    body = client.get("/healthz").json()
    assert body["release"] == "core-1.11.12+server-1.2.0+image"
    assert body["draining"] is False

    (tmp_path / "ana").write_text("draining\n")
    assert client.get("/healthz").json()["draining"] is True
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    r = client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert r.status_code == 503
    assert r.json()["code"] == "server_draining"
    assert r.json()["fix"] == "retry after the update"


def test_release_from_a_native_release_venv(monkeypatch):
    import hfim_server.api.server as server

    monkeypatch.delenv("FIM_RELEASE", raising=False)
    monkeypatch.setattr(sys, "prefix", "/opt/hfim/releases/core-1+server-2+py3.11/venv")
    monkeypatch.setattr(os.path, "realpath", lambda p: p)
    assert server._release() == "core-1+server-2+py3.11"


def test_cancel_a_queued_campaign_and_the_worker_skips_it(tmp_path, monkeypatch):
    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_QUEUE_NS", "ana")
    r = fakeredis.FakeStrictRedis()
    ledger = Ledger.open(":memory:")
    monkeypatch.setattr(server, "LEDGER", ledger)
    monkeypatch.setattr(server, "QUEUE", r)
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    ledger.record_submit("q1", "ana", "cfg", 1)
    WorkerAgent.enqueue(r, "q1", str(cfg), user="ana")
    assert ledger.active_campaigns() == ["q1"]

    client = TestClient(server.app)
    resp = client.post("/v1/campaigns/q1/cancel", params={"user": "ana"})
    assert resp.status_code == 200 and resp.json()["queued"] is True
    assert client.post("/v1/campaigns/q1/cancel",
                       params={"user": "bob"}).status_code == 404

    ran = []
    worker = WorkerAgent(r, worker_index=0, ledger=ledger,
                         runner_cmd=lambda *a: ran.append(a) or ["true"])
    assert worker.run_once(block_ms=50) == 1
    assert ran == []
    assert ledger.get_campaign("q1", "ana")["status"] == "cancelled"
    assert ledger.active_campaigns() == []


def test_redis_conf_and_seed(tmp_path, capsys):
    assert redis_acl.main(["conf"]) == 0
    conf = capsys.readouterr().out
    assert "aclfile /data/users.acl" in conf and "appendonly yes" in conf
    assert "requirepass" not in conf
    pw = tmp_path / "redis.pass"
    pw.write_text("s3cret\n")
    assert redis_acl.main(["seed", str(pw)]) == 0
    line = capsys.readouterr().out.strip()
    assert line == ("user default on #" + hashlib.sha256(b"s3cret").hexdigest()
                    + " ~* &* +@all")
    assert "s3cret" not in line


def _short_dir():
    # AF_UNIX paths are limited to about 100 bytes; pytest's tmp_path is not.
    import tempfile
    return tempfile.mkdtemp(prefix="sp", dir="/tmp")


def test_socket_mode_and_group(monkeypatch):
    from hfim_server.api.__main__ import bind_socket

    path = os.path.join(_short_dir(), "api.sock")
    monkeypatch.setenv("FIM_SOCKET_MODE", "666")
    monkeypatch.setenv("FIM_SOCKET_GID", str(os.getgid()))
    sock = bind_socket(path)
    try:
        st = os.stat(path)
        assert stat.S_IMODE(st.st_mode) == 0o666
        assert st.st_gid == os.getgid()
    finally:
        sock.close()


@pytest.mark.parametrize("program", ["gateway", "endpoint"])
def test_a_connection_outlives_the_idle_time_of_a_client(monkeypatch, program):
    """A client keeps an idle connection for 5 s. A request it sends just
    before that, over a slow link, arrives later than 5 s after the last
    answer and must still be served on the same connection."""
    import http.client
    import threading
    import time

    import uvicorn
    if program == "gateway":
        from hfim_server.api.__main__ import main
        addr = os.path.join(_short_dir(), "api.sock")
        monkeypatch.setenv("FIM_SOCKET_PATH", addr)
        family = socket.AF_UNIX
    else:
        from hfim_server.endpoint import main
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            addr = free.getsockname()
        monkeypatch.setenv("FIM_ACCESS_PORT", "%s:%d" % addr)
        family = socket.AF_INET
    servers = []
    init = uvicorn.Server.__init__

    def keep(self, *a, **kw):
        init(self, *a, **kw)
        servers.append(self)
    monkeypatch.setattr(uvicorn.Server, "__init__", keep)
    t = threading.Thread(target=main, daemon=True)
    t.start()
    try:
        end = time.monotonic() + 20
        while not (servers and servers[0].started):
            assert time.monotonic() < end and t.is_alive()
            time.sleep(0.05)
        with socket.socket(family, socket.SOCK_STREAM) as c:
            c.settimeout(10)
            c.connect(addr)
            for pause in (6.5, 0):
                c.sendall(b"GET /nothing-here HTTP/1.1\r\nHost: x\r\n\r\n")
                # Read the whole answer: one recv() may return the headers only.
                resp = http.client.HTTPResponse(c, method="GET")
                resp.begin()
                resp.read()
                assert resp.status in (401, 404)
                time.sleep(pause)
    finally:
        for s in servers:
            s.should_exit = True
        t.join(10)


@pytest.mark.skipif(not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials")
def test_peer_check_refuses_another_uid(monkeypatch):
    from hfim_server.api.auth import PeerCheckingSocket, allowed_uids_from_env

    monkeypatch.setenv("FIM_PEER_CHECK", "uid")
    monkeypatch.setenv("FIM_ACCOUNT_UID", str(os.getuid() + 4242))
    assert allowed_uids_from_env() == {0, os.getuid() + 4242}
    monkeypatch.delenv("FIM_PEER_CHECK")
    assert allowed_uids_from_env() is None

    path = os.path.join(_short_dir(), "p.sock")
    srv = PeerCheckingSocket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(4)
    try:
        srv.allowed = {os.getuid() + 4242}
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(path)
        with pytest.raises(BlockingIOError):
            srv.accept()
        assert c.recv(4096).startswith(b"HTTP/1.1 403")
        c.close()
        srv.allowed = {os.getuid()}
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(path)
        conn, _ = srv.accept()
        conn.close()
        c.close()
    finally:
        srv.close()


def test_health_reports_unknown_queue_and_ledger(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import hfim_server.api.server as server
    import hfim_server.v1.api as api
    from hfim_server.worker.agent import GROUP
    def unavailable():
        raise OSError("ledger offline")
    monkeypatch.setattr(server, "LEDGER", SimpleNamespace(enabled=True, active_campaigns=lambda: []))
    monkeypatch.setattr(api, "ledger", unavailable)
    queue = SimpleNamespace(xinfo_consumers=lambda *args: [], xinfo_groups=lambda *args: [
        {"name": GROUP, "lag": None, "pending": 0}])
    monkeypatch.setattr(server, "_queue_client", lambda: queue)
    result = TestClient(server.app).get("/healthz").json()
    assert result["ledger_error"] == "OSError"
    assert "queue_error" in result
    queue.xinfo_groups = lambda *args: []
    assert "queue_error" in server._queue_state()
