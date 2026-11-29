# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""SubmissionService: from a campaign file to an accepted Submission.

    prepare     local preflight, Snapshot, ids, journal entry `prepared`
                (no network)
    handshake   GET /v1/info, POST /v1/preflight; every refusal before any
                file moves
    send        blobs the Server lacks, then the Snapshot Manifest
    submit      POST /v1/submissions with Idempotency-Key, journal `submitted`

Connection is the one place that opens a route, asks for the Credential
and builds the ApiClient. It knows the Server Entry; the ApiClient does not.
"""
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from fim.core.artifacts.hashing import hash_bytes

from . import access
from .api import API_VERSION, ApiClient, ApiError
from .journal import ClientSubmission, JournalCampaign
from .preflight import Preflight, PreflightService, core_identity


def _hfim_home() -> Path:
    from fim.core.machine_binding import hfim_home
    return hfim_home()

BLOB_PARALLEL = 4
SUBMIT_ATTEMPTS = 3


class HandshakeRefused(Exception):
    def __init__(self, check: str, message: str, fix: str = ""):
        self.check, self.message, self.fix = check, message, fix
        super().__init__(f"{message}" + (f"\n  fix: {fix}" if fix else ""))


class Connection:
    """An open route to one Server, with its Credential and ApiClient."""

    def __init__(self, entry, *, on_open: Optional[Callable[[str], None]] = None):
        self.entry = entry
        self.route = None
        self._api: Optional[ApiClient] = None
        self._on_open = on_open

    def api(self) -> ApiClient:
        if self._api is None:
            self.route = access.open_route(self.entry)
            route, entry = self.route, self.entry
            try:
                access.credential_headers(entry, route)   # fail early, with the fix
            except Exception:
                self.close()
                raise
            self._api = ApiClient(route.base_url,
                                  lambda refresh: access.credential_headers(entry, route, refresh),
                                  tls=route.tls, proxy=route.proxy)
            if self._on_open:
                self._on_open(access.describe(entry))
        return self._api

    def close(self) -> None:
        api, self._api = self._api, None
        try:
            if api is not None:
                api.close()
        finally:
            route, self.route = self.route, None
            access.close_route(route)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def client_id(home: Optional[Path] = None) -> str:
    """A random id of this Local Machine, made once (~/.hfim/client-id)."""
    home = Path(home) if home else _hfim_home()
    f = home / "client-id"
    try:
        value = f.read_text().strip()
        if value:
            return value
    except OSError:
        pass
    home.mkdir(parents=True, exist_ok=True)
    value = secrets.token_hex(16)
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    return value


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.") or "repo"


def workspace_name(root: Path, cid: str) -> str:
    digest = hash_bytes(f"{cid}\0{Path(root).resolve()}".encode()).split(":", 1)[1]
    return f"{_slug(Path(root).name)}-{digest[:8]}"


def submission_id(root: Path, now: datetime, rand: str) -> str:
    return f"{_slug(Path(root).name)}-{now.strftime('%Y%m%dT%H%M%S')}-{rand}"


def _major(version: Any) -> str:
    return str(version or "").split(".", 1)[0]


def core_identity_fix(server: str, local: str) -> str:
    """The fix line of a Core Identity refusal. It names a release update
    only when the Server runs a release other than the local version: a
    1.11.12 client facing a 1.11.12 source build is not told to
    `hfim update v1.11.12`."""
    s_ver, l_ver = server.split("+")[0], local.split("+")[0]
    if "+" not in server and s_ver != l_ver:
        return (f"hfim update v{s_ver} here, or `hfim server update` to {local} by the "
                "Server administration")
    if "+" in server:
        return (f"the Server runs a source build of hfim; run the same hfim source "
                f"here, or ask the Server administration for `hfim server update` to {local}")
    return (f"the Server runs the release {server} and this Local Machine a source build; "
            f"install release {server} here, or ask for `hfim server update` to {local}")


@dataclass
class Prepared:
    submission: ClientSubmission
    preflight: Preflight


class SubmissionService:
    def __init__(self, entry, journal, root: Path, *, out: Callable[[str], None] = print,
                 utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 rand: Callable[[], str] = lambda: secrets.token_hex(3),
                 local_core: Optional[Callable[[], str]] = None,
                 preflight: Optional[PreflightService] = None,
                 client: Optional[Callable[[], str]] = None):
        self.entry, self.journal, self.root = entry, journal, Path(root).resolve()
        self.out = out
        self._utcnow, self._rand = utcnow, rand
        self._core = local_core or core_identity
        self._preflight = preflight or PreflightService(self.root)
        self._client = client or client_id

    # -- local --------------------------------------------------------------

    def prepare(self, campaign: Path, *, command: str = "run", rest: Optional[List[str]] = None,
                options: Optional[Dict[str, bool]] = None, save: bool = True) -> Prepared:
        pf = self._preflight.run(campaign, rest)
        for note in pf.notes:
            self.out(note)
        now = self._utcnow()
        sid = submission_id(self.root, now, self._rand())
        ws = workspace_name(self.root, self._client())
        core = self._core()
        snap = pf.snapshot.identity.to_dict()
        body = {
            "submission_id": sid,
            "workspace": ws,
            "snapshot": snap,
            "command": command,
            "campaigns": [pc.body() for pc in pf.campaigns],
            "options": {"no_build": False, "no_golden": False, "allow_stale": False,
                        **(options or {})},
            "forwarded_env": pf.forwarded_env,
            # The Transport kind stays out of every request:
            # the Server records the entry point it saw, the journal this one.
            "client": {"core_identity": core, "api_version": API_VERSION},
        }
        sub = ClientSubmission(
            submission_id=sid, server=self.entry.name, command=command, workspace=ws,
            snapshot=snap,
            campaigns=[JournalCampaign(pc.campaign_id, pc.config_path, pc.output_dir)
                       for pc in pf.campaigns],
            created=now.strftime("%Y-%m-%dT%H:%M:%SZ"), body=body,
            transport=access.transport_name(self.entry))
        if save:
            self.journal.save(sub)
        return Prepared(sub, pf)

    # -- with a Server ------------------------------------------------------

    def handshake(self, api: ApiClient, prepared: Prepared) -> Dict[str, Any]:
        pf = prepared.preflight
        info = api.info()
        local = self._core()
        if _major(info.get("api_version")) != _major(API_VERSION):
            raise HandshakeRefused(
                "api_version", f"the Server speaks Server API {info.get('api_version')}, "
                f"this hfim speaks {API_VERSION}",
                "update hfim on the Local Machine or the Server to the same release")
        server_core = str(info.get("core_identity") or "")
        if pf.included and server_core != local:
            from fim.core.configuration.includes import INCLUDE_CORE, reads_includes
            if not reads_includes(server_core):
                raise HandshakeRefused(
                    "include", f"these campaigns include other files ({', '.join(pf.included)}); "
                    f"hfim {'.'.join(map(str, INCLUDE_CORE))} or later reads `include:`, "
                    f"and the Server runs hfim {server_core or 'of no known version'}",
                    f"ask the Server administration for `hfim server update` to {local}")
        if info.get("core_identity") != local:
            raise HandshakeRefused(
                "core_identity", f"the Server runs hfim {info.get('core_identity')}, "
                f"this Local Machine runs {local}",
                core_identity_fix(str(info.get("core_identity") or ""), local))
        if info.get("draining"):
            raise HandshakeRefused("server_draining", "the Server is being updated and takes "
                                   "no Submission now", "retry after the update")
        fleet = info.get("fleet") or {}
        if int(fleet.get("live") or 0) < 1:
            raise HandshakeRefused("no_live_worker", "the Worker Fleet on the Server has no "
                                   "live worker, and a Submission never runs inline",
                                   "ask the Server administration to start the workers")
        need = pf.snapshot.manifest.size
        free = info.get("user_base_free_bytes")
        if free is not None and int(free) < need:
            raise HandshakeRefused("free_space", f"the User Base has {free} bytes free, the "
                                   f"Snapshot alone needs {need}",
                                   "free space in the User Base (hfim runs clean)")
        answer = api.preflight({"core_identity": local, "requirements": pf.requirements,
                                "snapshot_bytes": need,
                                "snapshot_files": len(pf.snapshot.manifest.entries)})
        unmet = answer.get("unmet") or []
        if unmet:
            lines = [f"{u.get('requirement')}: {u.get('message')}" for u in unmet]
            fixes = sorted({str(u.get("fix")) for u in unmet if u.get("fix")})
            raise HandshakeRefused("requirements", "the Server cannot run these campaigns:\n  "
                                   + "\n  ".join(lines), "; ".join(fixes))
        caps = answer.get("concurrency_cap") or {}
        for pc in pf.campaigns:
            if pc.campaign_id in caps:
                self.out(f"{pc.campaign_id}: at most {caps[pc.campaign_id]} injections at a time "
                         f"on {self.entry.name}")
        return info

    def send_snapshot(self, api: ApiClient, prepared: Prepared) -> int:
        """Send the blobs the Server lacks, then stage the Manifest. Returns
        the bytes sent. Every request here is idempotent."""
        snap = prepared.preflight.snapshot
        blobs = snap.blob_paths()
        sent = 0
        missing = api.blobs_query(sorted(blobs))
        for _ in range(3):
            unknown = [h for h in missing if h not in blobs]
            if unknown:
                raise ApiError(409, "unknown_blobs", f"the Server asks for content that is not "
                               f"in the Snapshot: {unknown[:3]}")

            def put(digest: str) -> int:
                data = blobs[digest].read_bytes()
                api.put_blob(digest, data)
                return len(data)

            with ThreadPoolExecutor(max_workers=BLOB_PARALLEL) as pool:
                sent += sum(pool.map(put, sorted(missing)))
            answer = api.put_snapshot(prepared.submission.workspace, snap.manifest.hash,
                                      snap.manifest.to_dict())
            if answer.get("state") != "missing":
                self.out(f"snapshot {snap.manifest.hash[:19]}: {len(snap.manifest.entries)} "
                         f"files, {sent} bytes sent")
                return sent
            missing = list(answer.get("missing") or [])
        raise ApiError(409, "snapshot_incomplete", "the Server still misses files of the "
                       "Snapshot after three rounds", "run the command again")

    def submit(self, conn: Connection, prepared: Prepared) -> Dict[str, Any]:
        """POST the Submission. After a lost answer the same body goes again
        with the same Idempotency-Key, so nothing starts twice."""
        sub = prepared.submission
        last: Optional[Exception] = None
        for attempt in range(SUBMIT_ATTEMPTS):
            try:
                answer = conn.api().submit(sub.body)
            except httpx.TransportError as e:
                last = e
                self.out(f"{sub.submission_id}: no answer to the submission ({e.__class__.__name__}), "
                         f"sending it again")
                conn.close()
                continue
            sub.state = "submitted"
            for c in sub.campaigns:
                c.state = "staged"
            self.journal.save(sub)
            return answer
        raise ApiError(0, "no_answer", f"the Server did not answer the submission: {last}",
                       f"hfim runs attach {sub.submission_id} sends it again")
