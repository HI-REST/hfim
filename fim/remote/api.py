# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ApiClient: the one client of Server API v1.

It knows a base URL, a header source and TLS settings, and nothing else
about the Server Entry. It never branches on how the route was opened or
how the Member is identified. A base URL `http+unix:///p`
(percent-encoded path) reaches a Unix socket; any other is HTTP(S).

Errors from the Server are `application/problem+json` with `code`,
`message` and `fix`; they become ApiError.
"""
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Union
from urllib.parse import quote, unquote

import httpx

API_VERSION = "1.0"
_UNIX = "http+unix://"
# The Server sends a keep-alive comment on an event stream at least every
# 15 s; a stream silent for longer than this is a lost route.
EVENT_READ_TIMEOUT = 90.0
# The comment the Server sends on a quiet event stream (every 15 s).
KEEPALIVE = "keep-alive"

Headers = Union[Dict[str, str], Callable[[bool], Dict[str, str]]]


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, fix: str = "",
                 body: Optional[Dict[str, Any]] = None):
        self.status, self.code, self.message, self.fix = status, code, message, fix
        self.body = body or {}
        super().__init__(f"{message} ({code}, HTTP {status})" + (f"\n  fix: {fix}" if fix else ""))


class Unauthorized(ApiError):
    """A 401 that a refreshed Credential did not cure."""


@dataclass
class Event:
    id: Optional[int]
    event: str
    data: Any


def _error(resp: httpx.Response) -> ApiError:
    body: Dict[str, Any] = {}
    try:
        body = resp.json()
    except ValueError:
        pass
    if not isinstance(body, dict):
        body = {}
    cls = Unauthorized if resp.status_code == 401 else ApiError
    return cls(resp.status_code, str(body.get("code") or f"http_{resp.status_code}"),
               str(body.get("message") or body.get("detail") or resp.reason_phrase or "error"),
               str(body.get("fix") or ""), body)


class ApiClient:
    def __init__(self, base_url: str, headers: Headers, *, tls: Optional[str] = None,
                 proxy: Optional[str] = None, timeout: float = 60.0):
        self._headers = headers if callable(headers) else (lambda refresh, h=dict(headers): h)
        self._timeout = timeout
        verify: Any = tls if tls else True
        if base_url.startswith(_UNIX):
            uds = unquote(base_url[len(_UNIX):])
            transport = httpx.HTTPTransport(uds=uds)
            self._client = httpx.Client(base_url="http://hfim-gateway", transport=transport,
                                        timeout=timeout, trust_env=False)
        else:
            kw: Dict[str, Any] = {"base_url": base_url.rstrip("/"), "timeout": timeout,
                                  "verify": verify}
            if proxy:
                kw["proxy"] = proxy
            self._client = httpx.Client(**kw)
        self.base_url = base_url

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- plumbing ------------------------------------------------------------

    def _send(self, method: str, path: str, *, headers: Optional[Dict[str, str]] = None,
              **kw) -> httpx.Response:
        for refresh in (False, True):
            h = dict(self._headers(refresh))
            h.update(headers or {})
            resp = self._client.request(method, path, headers=h, **kw)
            if resp.status_code != 401:
                return resp
        return resp

    def _json(self, method: str, path: str, ok=(200, 201), **kw) -> Any:
        resp = self._send(method, path, **kw)
        if resp.status_code not in ok:
            raise _error(resp)
        if not resp.content:
            return {}
        return resp.json()

    # -- Server API v1 -------------------------------------------------------

    def info(self) -> Dict[str, Any]:
        return self._json("GET", "/v1/info")

    def preflight(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._json("POST", "/v1/preflight", json=body)

    def blobs_query(self, hashes: List[str]) -> List[str]:
        return list(self._json("POST", "/v1/blobs/query", json={"hashes": hashes}).get("missing", []))

    def put_blob(self, digest: str, data: bytes) -> None:
        self._json("PUT", f"/v1/blobs/{quote(digest, safe='')}", content=data,
                   headers={"Content-Type": "application/octet-stream"})

    def put_snapshot(self, workspace: str, manifest_hash: str,
                     manifest: Dict[str, Any]) -> Dict[str, Any]:
        """`staged`, or {"missing": [...]} on a 409 the caller repairs."""
        resp = self._send("PUT", f"/v1/workspaces/{quote(workspace, safe='')}/snapshots/"
                                 f"{quote(manifest_hash, safe='')}", json=manifest)
        if resp.status_code in (200, 201):
            return resp.json()
        err = _error(resp)
        if resp.status_code == 409 and isinstance(err.body.get("missing"), list):
            return {"state": "missing", "missing": err.body["missing"]}
        raise err

    def submit(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._json("POST", "/v1/submissions", json=body,
                          headers={"Idempotency-Key": body["submission_id"]})

    def submissions(self, limit: int = 50) -> List[Dict[str, Any]]:
        return list(self._json("GET", "/v1/submissions", params={"limit": limit})
                    .get("submissions", []))

    def submission(self, sid: str) -> Dict[str, Any]:
        return self._json("GET", f"/v1/submissions/{quote(sid, safe='')}")

    def cancel(self, sid: str) -> Dict[str, Any]:
        return self._json("POST", f"/v1/submissions/{quote(sid, safe='')}/cancel")

    def events(self, sid: str, last_event_id: Optional[int] = None, *,
               keepalives: bool = False) -> Iterator[Event]:
        """Server-sent events after `last_event_id`. Ends when the Server
        closes the stream; a broken route raises httpx.TransportError.
        With `keepalives`, each keep-alive of the Server is also yielded, as
        Event(None, KEEPALIVE, None)."""
        headers = {"Accept": "text/event-stream"}
        if last_event_id is not None:
            headers["Last-Event-ID"] = str(last_event_id)
        timeout = httpx.Timeout(self._timeout, read=EVENT_READ_TIMEOUT)
        for refresh in (False, True):
            h = dict(self._headers(refresh))
            h.update(headers)
            with self._client.stream("GET", f"/v1/submissions/{quote(sid, safe='')}/events",
                                     headers=h, timeout=timeout) as resp:
                if resp.status_code == 401 and not refresh:
                    continue
                if resp.status_code != 200:
                    resp.read()
                    raise _error(resp)
                yield from _parse_sse(resp.iter_lines(), keepalives)
                return

    def campaign_manifest(self, sid: str, cid: str) -> Dict[str, Any]:
        return self._json("GET", f"/v1/submissions/{quote(sid, safe='')}/campaigns/"
                                 f"{quote(cid, safe='')}/manifest")

    def download(self, sid: str, cid: str, rel: str, dest: Path) -> None:
        """One file of a campaign directory into `dest`, resuming a partial
        copy with a Range request."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        have = dest.stat().st_size if dest.is_file() else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        url = (f"/v1/submissions/{quote(sid, safe='')}/campaigns/{quote(cid, safe='')}"
               f"/files/{quote(rel)}")
        for refresh in (False, True):
            h = dict(self._headers(refresh))
            h.update(headers)
            with self._client.stream("GET", url, headers=h) as resp:
                if resp.status_code == 401 and not refresh:
                    continue
                if resp.status_code == 416:      # the partial copy is already whole
                    return
                if resp.status_code not in (200, 206):
                    resp.read()
                    raise _error(resp)
                mode = "ab" if resp.status_code == 206 else "wb"
                with open(dest, mode) as fh:
                    for chunk in resp.iter_bytes():
                        fh.write(chunk)
                return

    def log(self, sid: str) -> bytes:
        resp = self._send("GET", f"/v1/submissions/{quote(sid, safe='')}/log")
        if resp.status_code != 200:
            raise _error(resp)
        return resp.content

    def delete_results(self, sid: str, cid: str, manifest_hash: str) -> Dict[str, Any]:
        return self._json("DELETE", f"/v1/submissions/{quote(sid, safe='')}/results",
                          params={"campaign": cid, "manifest_hash": manifest_hash})

    def goldens(self, workspace: str) -> Dict[str, Any]:
        return self._json("GET", f"/v1/workspaces/{quote(workspace, safe='')}/goldens")

    def put_notify(self, body: Dict[str, Any]) -> Dict[str, Any]:
        return self._json("PUT", "/v1/notify", json=body)


def _parse_sse(lines: Iterator[str], keepalives: bool = False) -> Iterator[Event]:
    eid: Optional[int] = None
    name, data = "message", []
    for line in lines:
        if line == "":
            if data or eid is not None:
                raw = "\n".join(data)
                try:
                    payload = json.loads(raw) if raw else None
                except ValueError:
                    payload = raw
                yield Event(eid, name, payload)
            eid, name, data = None, "message", []
            continue
        if line.startswith(":"):
            # A keep-alive carries nothing, but it proves that the route works.
            if keepalives and line[1:].strip() == KEEPALIVE:
                yield Event(None, KEEPALIVE, None)
            continue
        field_, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field_ == "id":
            try:
                eid = int(value)
            except ValueError:
                eid = None
        elif field_ == "event":
            name = value
        elif field_ == "data":
            data.append(value)
