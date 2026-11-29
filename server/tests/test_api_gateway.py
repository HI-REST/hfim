# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""FIM gateway unit tests, offline.

Covers package import, peer authentication, submit and streaming without a
real Unix socket or a real campaign. We stub the runner with a tiny script that echoes lines and exits,
so the test exercises spawn + SSE streaming + done-frame faithfully and fast.

The LIVE gateway run (real /run/fim/api.sock, real run_campaign.py) is
not covered here.
"""
import json
import os
import sys
import tempfile

import pytest

pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


# ── package imports clean ──────────────────────────────────────────
def test_imports_clean():
    import hfim_server.api.auth as auth
    import hfim_server.api.server as server

    assert hasattr(auth, "peer_user")
    assert hasattr(server, "app")


# ── peer_user maps fim-<name> -> <name>, else 403 ──────────────────
def test_username_for_uid_strips_prefix(monkeypatch):
    import pwd

    import hfim_server.api.auth as auth

    class FakePw:
        pw_name = "fim-enrique"

    monkeypatch.setattr(pwd, "getpwuid", lambda uid: FakePw())
    assert auth.username_for_uid(1234) == "enrique"


def test_username_for_uid_rejects_non_fim(monkeypatch):
    import pwd

    import hfim_server.api.auth as auth

    class FakePw:
        pw_name = "root"

    monkeypatch.setattr(pwd, "getpwuid", lambda uid: FakePw())
    with pytest.raises(HTTPException) as exc:
        auth.username_for_uid(0)
    assert exc.value.status_code == 403


# ── submit spawns runner on a config PATH; stream faithful ──
@pytest.fixture
def stub_runner(monkeypatch):
    """Replace the real runner argv with a stub that echoes 3 lines.

    The stub ignores the config path's contents but proves the gateway
    passes a PATH and streams child stdout line-by-line.
    """
    import hfim_server.api.server as server

    stub = (
        "import sys\n"
        "for i in range(3):\n"
        "    print(f'inj {i}', flush=True)\n"
        "print('Results saved to: /srv/x', flush=True)\n"
        "sys.exit(0)\n"
    )
    fd, stub_path = tempfile.mkstemp(suffix="_runner.py")
    with os.fdopen(fd, "w") as f:
        f.write(stub)

    def fake_cmd(config_path, campaign_id=None):
        # Prove the gateway received a real PATH.
        assert os.path.isfile(config_path)
        return [sys.executable, stub_path]

    monkeypatch.setattr(server, "_runner_cmd", fake_cmd)
    yield
    os.unlink(stub_path)


def test_submit_and_stream(stub_runner):
    import hfim_server.api.server as server

    # A throwaway but VALID config -- the gateway validates config contents up
    # front (apply_defaults + validate_config) and rejects an incomplete one with
    # a 400 before dispatch, so the stub must carry the required fields.
    fd, cfg = tempfile.mkstemp(suffix=".yaml")
    os.write(fd, b"benchmark: stub\nseed: 42\nnum_injections: 1\n"
                 b"fault_model: single_bit_flip\ntarget_types:\n  - register\n"
                 b"auto_registers: true\ntimeout: 10\n")
    os.close(fd)

    client = TestClient(server.app)
    try:
        resp = client.post("/v1/campaigns", json={"config_path": cfg})
        assert resp.status_code == 200
        cid = resp.json()["campaign_id"]
        assert cid

        lines = []
        done = None
        with client.stream("GET", f"/v1/campaigns/{cid}/stream") as s:
            for raw in s.iter_lines():
                if not raw or not raw.startswith("data:"):
                    continue
                payload = json.loads(raw[len("data:"):].strip())
                if "line" in payload:
                    lines.append(payload["line"])
                elif payload.get("event") == "done":
                    done = payload
                    break

        assert lines == ["inj 0", "inj 1", "inj 2", "Results saved to: /srv/x"]
        assert done is not None and done["rc"] == 0
    finally:
        os.unlink(cfg)


def test_submit_missing_config_400():
    import hfim_server.api.server as server

    client = TestClient(server.app)
    resp = client.post(
        "/v1/campaigns", json={"config_path": "/nonexistent/path.yaml"}
    )
    assert resp.status_code == 400


def test_healthz():
    import hfim_server.api.server as server

    client = TestClient(server.app)
    body = client.get("/healthz").json()
    # Liveness, plus what `hfim server install|update` reads.
    assert body["ok"] is True
    for key in ("release", "versions", "workers_live", "queued", "running",
                "draining", "unfetched", "active"):
        assert key in body, key
