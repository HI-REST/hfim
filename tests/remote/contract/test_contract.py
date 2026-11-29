# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server API v1 contract suite: one fixture Submission end to end through
the client of hfim, its recorded request sequence, and the answers the
client relies on (problem+json, idempotency, cancel of a terminal
Submission, notify). See conftest.py for the two Servers it runs against."""
import json
import re
from typing import Any, Dict, List

import httpx
import pytest

from .conftest import save

_ID = re.compile(r"(sha256:[0-9a-f]{64}|[0-9a-f]{64}|[A-Za-z0-9._-]+-\d{8}T\d{6}-[0-9a-f]{6}"
                 r"|fibonacci_\d{8}_\d{6}_\d{6}|[A-Za-z0-9._-]+-[0-9a-f]{8})")


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return _ID.sub("<id>", value)
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in ("git_commit", "core_identity", "dirty"):
                out[k] = "<value>"
            elif k in ("size", "snapshot_bytes", "mode"):
                out[k] = "<n>"
            else:
                out[k] = _norm(v)
        return out
    return value


@pytest.fixture
def recorder(monkeypatch):
    seen: List[Dict[str, Any]] = []
    original = httpx.Client.send

    def send(self, request, *a, **kw):
        body = None
        ctype = request.headers.get("content-type", "")
        if ctype.startswith("application/json"):
            body = json.loads(request.content or b"null")
        elif request.method == "PUT":
            body = {"bytes": "<blob>"}
        seen.append({"method": request.method, "path": request.url.path,
                     "query": request.url.query.decode() if request.url.query else "",
                     "body": body,
                     "headers": {k: request.headers[k] for k in ("idempotency-key",
                                                                 "last-event-id", "range")
                                 if k in request.headers}})
        return original(self, request, *a, **kw)
    monkeypatch.setattr(httpx.Client, "send", send)
    return seen


def _sequence(seen):
    """Blob uploads run four at a time; their order is not part of the
    contract, so a run of them is sorted (as the fake Gateway does)."""
    out, run = [], []
    for r in seen:
        n = {k: _norm(v) for k, v in r.items()}
        if r["method"] == "PUT" and r["path"].startswith("/v1/blobs/"):
            run.append(n)
            continue
        out.extend(sorted(run, key=lambda x: json.dumps(x, sort_keys=True)))
        run = []
        out.append(n)
    out.extend(sorted(run, key=lambda x: json.dumps(x, sort_keys=True)))
    return out


def test_contract_one_submission(server, repo, recorder):
    from fim.remote.commands import run_remote
    lines: List[str] = []
    rc = run_remote(server["entry_name"], str(repo / "campaigns" / "contract.yaml"), [],
                    out=lines.append)
    assert rc == 0, "\n".join(lines[-40:])
    sid = next(l.split()[1] for l in lines if l.startswith("submitted "))
    results = list((repo / "results").iterdir())
    assert len(results) == 1 and (results[0] / "injections.csv").is_file()
    seq = _sequence(recorder)
    paths = [r["path"] for r in seq]
    assert paths[:2] == ["/v1/info", "/v1/preflight"]
    assert "/v1/blobs/query" in paths and "/v1/submissions" in paths
    assert any(p.endswith("/events") for p in paths) and any(p.endswith("/manifest") for p in paths)
    assert any(r["headers"].get("idempotency-key") for r in seq)
    save("contract-sequence.json", {"server": server["name"], "transport": server["transport"],
                                    "credential": server["credential"], "submission": sid,
                                    "sequence": seq})


def test_contract_answers_the_client_relies_on(server, repo):
    from fim.remote import servers
    from fim.remote.api import ApiError
    from fim.remote.submit import Connection
    entry = servers.load(server["servers_file"]).get(server["entry_name"])
    with Connection(entry) as conn:
        api = conn.api()
        info = api.info()
        for key in ("api_version", "core_identity", "server_release", "server_identity",
                    "simulators", "fleet", "user_base_free_bytes", "limits", "access",
                    "draining"):
            assert key in info, key
        with pytest.raises(ApiError) as e:
            api.submission("no-such-20000101T000000-000000")
        assert e.value.status == 404 and e.value.code == "not_found"
        subs = api.submissions(5)
        assert subs and {"submission_id", "state", "campaigns"} <= set(subs[0])
        done = next(s for s in subs if s["state"] in ("succeeded", "failed", "cancelled"))
        assert api.cancel(done["submission_id"])["state"] == done["state"]
        assert api.blobs_query(["sha256:" + "0" * 64]) == ["sha256:" + "0" * 64]
        with pytest.raises(ApiError) as e:
            api.put_blob("sha256:" + "0" * 64, b"not that content")
        assert e.value.code == "hash_mismatch"
        assert api.put_notify({"telegram": {"chat_id": "1"}})["ok"] is True
