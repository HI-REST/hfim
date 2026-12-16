# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An in-process implementation of Server API v1: the contract double the
remote tests use.

It serves the Server API v1 endpoints on a loopback TCP
port and on a Unix socket, with the idempotency rules the client relies on,
and records every request (method, path, body, the headers that matter) so
a test can compare request sequences across adapters.

Execution is scripted, not simulated: an accepted Submission ends with the
outcome `self.outcome`, emits a fixed list of events, and its campaigns get
a small result directory derived from the campaign id and the Snapshot.
Knobs on the instance (core_identity, live_workers, draining, unmet,
tokens, drop_submit_answers, break_stream_after, ...) produce every refusal
and failure the remote tests need.
"""
import json
import os
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from fim.core.artifacts.hashing import hash_bytes
from fim.core.artifacts.records import canonical_json

API_VERSION = "1.0"


def problem(status: int, code: str, message: str, fix: str = "", **extra) -> tuple:
    body = {"type": "about:blank", "status": status, "code": code, "message": message}
    if fix:
        body["fix"] = fix
    body.update(extra)
    return status, body


class FakeGateway:
    def __init__(self, core_identity: str):
        self.core_identity = core_identity
        self.api_version = API_VERSION
        self.live_workers = 2
        self.free_bytes = 10 * 1024 ** 3
        self.draining = False
        # Drain between the handshake and the submission (a race the client
        # still has to report with the fix).
        self.drain_at_submit = False
        self.unmet: List[Dict[str, str]] = []
        # The native simulator packages of this Server; a campaign that pins
        # another one is an unmet Campaign Requirement.
        self.installed = {"hfim-sim-qemu@9.2.3"}
        # The hfim-sdk versions of its Machine Registry.
        self.sdks = {"1.0.0"}
        self.concurrency_cap = 4
        # None: any request is served. A set: requests need one of these
        # bearer tokens, or no Authorization at all when allow_anonymous.
        self.tokens: Optional[set] = None
        self.allow_anonymous = True
        self.outcome = "succeeded"
        self.exit_code = 0
        self.drop_submit_answers = 0       # close the connection after acting
        self.drop_blob_after: Optional[int] = None
        self.break_stream_after: List[int] = []   # per attach attempt: events before a break
        self.keepalive = False             # one keep-alive at the start of every attach
        self.lock = threading.RLock()
        self.requests: List[Dict[str, Any]] = []
        self.blobs: Dict[str, bytes] = {}
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.submissions: Dict[str, Dict[str, Any]] = {}
        self.notify: Optional[Dict[str, Any]] = None
        # GET /v1/workspaces/{ws}/goldens: workspace -> entries.
        self.goldens: Dict[str, List[Dict[str, Any]]] = {}
        # The commands this Server runs; a 1.4 Gateway ran `run` only.
        self.commands = {"run", "build", "golden"}
        self.blob_puts = 0
        self._servers: List[socketserver.BaseServer] = []
        self.port: Optional[int] = None
        self.socket_path: Optional[str] = None

    # -- serving ----------------------------------------------------------------

    def start_tcp(self) -> str:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        server.daemon_threads = True
        self.port = server.server_address[1]
        self._serve(server)
        return f"http://127.0.0.1:{self.port}"

    def start_unix(self, path: str) -> str:
        if os.path.exists(path):
            os.unlink(path)
        server = _UnixHTTPServer(path, _handler(self))
        self.socket_path = path
        self._serve(server)
        return path

    def _serve(self, server) -> None:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True).start()
        self._servers.append(server)

    def stop(self) -> None:
        for s in self._servers:
            s.shutdown()
            s.server_close()
        if self.socket_path and os.path.exists(self.socket_path):
            os.unlink(self.socket_path)

    def reset(self) -> None:
        """Forget every object, as a Server that never saw this Member."""
        with self.lock:
            self.requests.clear()
            self.blobs.clear()
            self.snapshots.clear()
            self.submissions.clear()
            self.blob_puts = 0

    # -- recording --------------------------------------------------------------

    def sequence(self) -> List[Dict[str, Any]]:
        """The recorded requests without the Authorization header, with the
        runs of concurrent blob uploads in hash order (they may interleave)."""
        out: List[Dict[str, Any]] = []
        run: List[Dict[str, Any]] = []
        for r in self.requests:
            r = {k: v for k, v in r.items() if k != "authorization"}
            if r["method"] == "PUT" and r["path"].startswith("/v1/blobs/"):
                run.append(r)
                continue
            out.extend(sorted(run, key=lambda x: x["path"]))
            run = []
            out.append(r)
        out.extend(sorted(run, key=lambda x: x["path"]))
        return out

    # -- endpoints --------------------------------------------------------------

    def _auth(self, auth: Optional[str]) -> Optional[tuple]:
        if self.tokens is None:
            return None
        if auth is None and self.allow_anonymous:
            return None
        if auth and auth.startswith("Bearer ") and auth[7:] in self.tokens:
            return None
        return problem(401, "unauthorized", "no valid Access Token",
                       "hfim remote login NAME")

    def info(self) -> Dict[str, Any]:
        return {"api_version": self.api_version, "core_identity": self.core_identity,
                "server_version": "fake", "server_release": "fake", "server_identity": "member",
                "simulators": [{"name": "hfim-sim-qemu", "version": "9.2.3", "forms": ["native"]}],
                "fleet": {"live": self.live_workers, "size": self.live_workers},
                "user_base_free_bytes": self.free_bytes,
                "limits": {"max_blob_bytes": 1 << 30, "max_snapshot_files": 100000},
                "access": {"port": None, "accounts": True, "identity": True},
                "draining": self.draining}

    def preflight(self, body: Dict[str, Any]) -> Dict[str, Any]:
        campaigns = (body.get("requirements") or {}).get("campaigns", [])
        caps = {c["campaign_id"]: self.concurrency_cap for c in campaigns}
        unmet = list(self.unmet)
        sdk = (body.get("requirements") or {}).get("sdk")
        if sdk:
            want = tuple(int(x) for x in sdk.split("@")[-1].split("."))
            if not any(tuple(int(x) for x in v.split("."))[:len(want)] >= want
                       for v in self.sdks):
                unmet.append({"requirement": "sdk",
                              "message": f"hfim.yaml pins {sdk}, and this Server has no "
                                         f"hfim-sdk of that version or newer",
                              "fix": f"ask the Server administration for {sdk}"})
        for c in campaigns:
            pin = c.get("simulator")
            if pin and pin not in self.installed:
                unmet.append({"requirement": "simulator",
                              "message": f"{c['config_path']} pins {pin}, which this Server "
                                         f"has not installed",
                              "fix": f"ask the Server administration for {pin}"})
            if c.get("runtime") == "docker":
                unmet.append({"requirement": "runtime",
                              "message": f"{c['config_path']} sets runtime: docker",
                              "fix": "a Server runs its simulator native"})
        return {"ok": not unmet, "unmet": unmet, "concurrency_cap": caps}

    def stage(self, workspace: str, mhash: str, manifest: Dict[str, Any]) -> tuple:
        if hash_bytes(canonical_json(manifest)) != mhash:
            return problem(400, "manifest_hash", "the Manifest does not have this hash")
        missing = sorted({f["hash"] for f in manifest.get("files", [])} - set(self.blobs))
        if missing:
            return problem(409, "blobs_missing", "the Server lacks blobs of this Snapshot",
                           missing=missing)
        self.snapshots[f"{workspace}/{mhash}"] = manifest
        return 201, {"state": "staged"}

    def submit(self, key: Optional[str], body: Dict[str, Any]) -> tuple:
        if self.draining or self.drain_at_submit:
            return problem(503, "server_draining", "the Server is being updated",
                           "retry after the update")
        if not self.live_workers:
            return problem(503, "no_live_worker", "no live worker", "start the workers")
        sid = body.get("submission_id")
        if key != sid:
            return problem(400, "idempotency_key", "Idempotency-Key must be the Submission Id")
        known = self.submissions.get(sid)
        if known is not None:
            if known["body"] != body:
                return problem(409, "idempotency_conflict", "another body under this key")
            return 200, known["answer"]
        if body.get("command", "run") not in self.commands:
            return problem(400, "command_unsupported",
                           f"this Server runs `run` Submissions, not {body.get('command')!r}")
        snap = body["snapshot"]
        if f"{body['workspace']}/{snap['manifest_hash']}" not in self.snapshots:
            return problem(409, "snapshot_not_staged", "stage the Snapshot first")
        for c in body["campaigns"]:
            for other in self.submissions.values():
                if any(o["campaign_id"] == c["campaign_id"] for o in other["body"]["campaigns"]):
                    return problem(409, "campaign_id_exists", f"{c['campaign_id']} exists")
        answer = {"submission_id": sid, "state": "staged",
                  "campaigns": [{"campaign_id": c["campaign_id"], "state": "staged"}
                                for c in body["campaigns"]]}
        self.submissions[sid] = {"body": body, "answer": answer, "state": "staged",
                                 "events": self._script(body), "results": self._results(body),
                                 "deleted": set()}
        return 201, answer

    def _script(self, body: Dict[str, Any]) -> List[Dict[str, Any]]:
        ev: List[Dict[str, Any]] = [{"event": "state", "data": {"state": "preparing"}},
                                    {"event": "log", "data": {"line": "building app"}},
                                    {"event": "state", "data": {"state": "running"}}]
        camps = {}
        for c in body["campaigns"]:
            cid = c["campaign_id"]
            ev.append({"event": "progress", "data": {"campaign_id": cid, "completed": 5,
                                                     "total": 10, "outcomes": {"masked": 5}}})
            ev.append({"event": "log", "data": {"line": f"{cid}: injection 10/10"}})
            ev.append({"event": "state", "data": {"campaign_id": cid, "state": self.outcome}})
            camps[cid] = {"state": self.outcome, "exit_code": self.exit_code}
        ev.append({"event": "end", "data": {"state": self.outcome, "campaigns": camps}})
        for i, e in enumerate(ev, 1):
            e["id"] = i
        return ev

    def _results(self, body: Dict[str, Any]) -> Dict[str, Dict[str, bytes]]:
        out = {}
        if body.get("command", "run") != "run":
            return out      # a build or golden Submission keeps what it made
        for c in body["campaigns"]:
            cid = c["campaign_id"]
            prov = {"campaign_id": cid, "neutral": {
                "machine": "fake", "submission_id": body["submission_id"],
                "snapshot_identity": body["snapshot"], "core_identity": self.core_identity,
                "transport": "socket"}}
            out[cid] = {
                "injections.csv": f"injection_id,outcome\n1,masked\n# {cid}\n".encode(),
                "summary.json": json.dumps({"campaign_id": cid, "masked": 10}).encode(),
                "provenance.json": json.dumps(prov, sort_keys=True).encode(),
                "logs/campaign.log": b"x" * 70000 + cid.encode(),
            }
        return out

    def manifest(self, sid: str, cid: str) -> tuple:
        sub = self.submissions.get(sid)
        if not sub or cid not in sub["results"] or cid in sub["deleted"]:
            return problem(404, "not_found", f"no campaign {cid}")
        files = [{"path": p, "size": len(b), "hash": hash_bytes(b), "mode": 0o644}
                 for p, b in sorted(sub["results"][cid].items())]
        mh = hash_bytes(canonical_json(sorted(({"path": f["path"], "hash": f["hash"]}
                                               for f in files), key=lambda f: f["path"])))
        return 200, {"campaign_id": cid, "output_dir": "results", "manifest_hash": mh,
                     "files": files}


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def _handler(gw: FakeGateway):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, *a):
            pass

        def address_string(self):
            return "fake-client"

        def _body(self) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _send(self, status: int, body: Any, ctype: str = "application/json",
                  extra: Optional[Dict[str, str]] = None) -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            if status >= 400 and ctype == "application/json":
                ctype = "application/problem+json"
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _record(self, raw: bytes) -> Dict[str, Any]:
            parts = urlsplit(self.path)
            body: Any = None
            if raw:
                if (self.headers.get("Content-Type") or "").startswith("application/json"):
                    body = json.loads(raw)
                else:
                    body = {"bytes": hash_bytes(raw)}
            rec = {"method": self.command, "path": unquote(parts.path), "query": parts.query,
                   "body": body,
                   "headers": {k: self.headers[k] for k in ("Idempotency-Key", "Last-Event-ID",
                                                            "Range") if self.headers.get(k)},
                   "authorization": self.headers.get("Authorization")}
            with gw.lock:
                gw.requests.append(rec)
            return rec

        def _dispatch(self):
            raw = self._body()
            rec = self._record(raw)
            denied = gw._auth(rec["authorization"])
            if denied:
                return self._send(*denied)
            path, q = rec["path"], parse_qs(rec["query"])
            seg = path.strip("/").split("/")
            m = self.command
            with gw.lock:
                if m == "GET" and path == "/v1/info":
                    return self._send(200, gw.info())
                if m == "POST" and path == "/v1/preflight":
                    return self._send(200, gw.preflight(rec["body"] or {}))
                if m == "POST" and path == "/v1/blobs/query":
                    hashes = (rec["body"] or {}).get("hashes", [])
                    return self._send(200, {"missing": [h for h in hashes if h not in gw.blobs]})
                if m == "PUT" and seg[:2] == ["v1", "blobs"] and len(seg) == 3:
                    gw.blob_puts += 1
                    if gw.drop_blob_after is not None and gw.blob_puts > gw.drop_blob_after:
                        self.close_connection = True
                        self.connection.close()
                        return None
                    if hash_bytes(raw) != seg[2]:
                        return self._send(*problem(400, "hash_mismatch", "content and hash differ"))
                    gw.blobs[seg[2]] = raw
                    return self._send(201, {"stored": seg[2]})
                if m == "PUT" and seg[:2] == ["v1", "workspaces"] and seg[3:4] == ["snapshots"]:
                    return self._send(*gw.stage(seg[2], seg[4], rec["body"] or {}))
                if m == "POST" and path == "/v1/submissions":
                    status, body = gw.submit(self.headers.get("Idempotency-Key"), rec["body"])
                    if gw.drop_submit_answers > 0 and status < 400:
                        gw.drop_submit_answers -= 1
                        self.close_connection = True
                        self.connection.close()
                        return None
                    return self._send(status, body)
                if m == "GET" and path == "/v1/submissions":
                    limit = int((q.get("limit") or ["50"])[0])
                    subs = [{"submission_id": k, "state": v["state"],
                             "campaigns": v["answer"]["campaigns"]}
                            for k, v in list(gw.submissions.items())[:limit]]
                    return self._send(200, {"submissions": subs})
                if m == "GET" and seg[:2] == ["v1", "workspaces"] and seg[3:] == ["goldens"]:
                    return self._send(200, {"workspace": seg[2],
                                            "goldens": gw.goldens.get(seg[2], [])})
                if m == "PUT" and path == "/v1/notify":
                    gw.notify = rec["body"]
                    return self._send(200, {"ok": True})
                if seg[:2] == ["v1", "submissions"] and len(seg) >= 3:
                    sid = seg[2]
                    sub = gw.submissions.get(sid)
                    if sub is None:
                        return self._send(*problem(404, "not_found", f"no Submission {sid}"))
                    if m == "GET" and len(seg) == 3:
                        return self._send(200, {
                            "submission_id": sid, "state": sub["state"],
                            "campaigns": [{"campaign_id": c["campaign_id"], "state": sub["state"],
                                           "progress": {"submitted": 10, "completed": 10},
                                           "golden_key": "0123456789abcdef",
                                           "keys": {"build": "fedcba9876543210",
                                                    "golden": "0123456789abcdef"}}
                                          for c in sub["body"]["campaigns"]]})
                    if m == "POST" and seg[3:] == ["cancel"]:
                        if sub["state"] not in ("succeeded", "failed", "cancelled"):
                            sub["state"] = "cancelled"
                        return self._send(200, {"submission_id": sid, "state": sub["state"]})
                    if m == "GET" and seg[3:] == ["log"]:
                        return self._send(200, f"log of {sid}\n".encode(), "text/plain")
                    if m == "DELETE" and seg[3:] == ["results"]:
                        cid = (q.get("campaign") or [""])[0]
                        status, man = gw.manifest(sid, cid)
                        if status != 200:
                            return self._send(status, man)
                        if man["manifest_hash"] != (q.get("manifest_hash") or [""])[0]:
                            return self._send(*problem(409, "manifest_changed", "not deleted"))
                        sub["deleted"].add(cid)
                        return self._send(200, {"deleted": cid})
                    if m == "GET" and len(seg) == 6 and seg[3] == "campaigns" and seg[5] == "manifest":
                        return self._send(*gw.manifest(sid, seg[4]))
                    if m == "GET" and len(seg) >= 7 and seg[3] == "campaigns" and seg[5] == "files":
                        cid, rel = seg[4], "/".join(seg[6:])
                        data = (sub["results"].get(cid) or {}).get(rel)
                        if data is None:
                            return self._send(*problem(404, "not_found", rel))
                        rng = self.headers.get("Range")
                        if rng and rng.startswith("bytes="):
                            start = int(rng[6:].split("-")[0])
                            if start >= len(data):
                                return self._send(416, b"", "application/octet-stream")
                            return self._send(206, data[start:], "application/octet-stream")
                        return self._send(200, data, "application/octet-stream")
                    if m == "GET" and seg[3:] == ["events"]:
                        events = list(sub["events"])
                        sub["state"] = gw.outcome
                        attempt = sub.setdefault("attaches", 0)
                        sub["attaches"] = attempt + 1
                        brk = gw.break_stream_after[attempt] if attempt < len(gw.break_stream_after) else None
                    else:
                        return self._send(*problem(404, "not_found", path))
                else:
                    return self._send(*problem(404, "not_found", path))
            return self._events(events, self.headers.get("Last-Event-ID"), brk)

        def _events(self, events, last, brk):
            after = int(last) if last else 0
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(b": hello\n\n")
            if gw.keepalive:
                self.wfile.write(b": keep-alive\n\n")
            sent = 0
            for e in events:
                if e["id"] <= after:
                    continue
                if brk is not None and sent >= brk:
                    self.wfile.flush()
                    self.close_connection = True
                    return None
                self.wfile.write(f"id: {e['id']}\nevent: {e['event']}\n"
                                 f"data: {json.dumps(e['data'])}\n\n".encode())
                sent += 1
            self.wfile.flush()
            return None

        do_GET = do_POST = do_PUT = do_DELETE = _dispatch

    return Handler
