# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server API v1 endpoints, mounted on the Gateway app.

Errors are application/problem+json with `code`, `message` and `fix`. The
owner of a Submission is the Server Identity of the request (identity.py);
a Submission of another Member answers 404, as a missing one does. Blobs,
Snapshots and Workspaces belong to the Server Account: Members who share one
(accounts: false) share its Unix user too, so they are not kept from each
other there.
"""
import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from hfim_server.v1 import identity
from hfim_server.v1.jobs import cancel_submission, deliver, prepare_job
from hfim_server.v1.ledger import V1Ledger
from hfim_server.v1.store import (Store, StoreError, campaign_manifest_hash, check_digest,
                                  check_name, free_bytes, safe_rel)

API_VERSION = "1.0"
COMMANDS = ("build", "golden", "run")
MAX_BLOB_BYTES = int(os.environ.get("FIM_V1_MAX_BLOB_BYTES", str(1 << 30)))
MAX_SNAPSHOT_FILES = int(os.environ.get("FIM_V1_MAX_SNAPSHOT_FILES", "100000"))
KEEPALIVE_S = float(os.environ.get("FIM_V1_KEEPALIVE_S", "15"))

router = APIRouter()
_LEDGER: Optional[V1Ledger] = None
_STORE: Optional[Store] = None


def ledger() -> V1Ledger:
    global _LEDGER
    if _LEDGER is None:
        _LEDGER = V1Ledger.from_env()
    return _LEDGER


def store() -> Store:
    global _STORE
    if _STORE is None:
        _STORE = Store()
    return _STORE


def problem(status: int, code: str, message: str, fix: str = "", **extra) -> JSONResponse:
    body = {"type": "about:blank", "status": status, "code": code, "message": message}
    if fix:
        body["fix"] = fix
    body.update(extra)
    return JSONResponse(status_code=status, content=body,
                        media_type="application/problem+json")


def _from(e: StoreError) -> JSONResponse:
    return problem(e.status, e.code, e.message, e.fix, **e.extra)


def _who(request: Request):
    return identity.member_and_entry(request.scope, request.headers)


# -- info and preflight ------------------------------------------------------------

def _server_version() -> Optional[str]:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("hfim-server")
    except PackageNotFoundError:
        return None


def _simulators() -> List[Dict[str, Any]]:
    """The native simulator packages of the Machine Registry."""
    import yaml
    home = Path(os.environ.get("HFIM_HOME", "/opt/hfim/home")) / "simulators"
    out = []
    for manifest in sorted(home.glob("*/*/manifest.yaml")):
        try:
            data = yaml.safe_load(manifest.read_text()) or {}
        except Exception:  # noqa: BLE001
            data = {}
        out.append({"name": manifest.parent.parent.name, "version": manifest.parent.name,
                    "forms": ["native"], "qemu_patches": list(data.get("qemu_patches") or [])})
    return out


def _sdks() -> List[str]:
    """The hfim-sdk versions of the Machine Registry."""
    home = Path(os.environ.get("HFIM_HOME", "/opt/hfim/home")) / "sdk"
    return sorted((m.parent.name for m in home.glob("*/manifest.yaml")
                   if (m.parent / "build.sh").is_file()), key=_vkey)


def _vkey(version: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in version.split("."))


def _access() -> Dict[str, Any]:
    check = os.environ.get("FIM_PEER_CHECK", "").strip()
    return {"accounts": check == "uid", "identity": check != "none",
            "port": os.environ.get("FIM_ACCESS_PORT", "").strip() or None}


def _fleet() -> Dict[str, int]:
    from hfim_server.api import server
    live = 0
    try:
        live = int(server._queue_state().get("workers_live") or 0)
    except Exception:  # noqa: BLE001
        live = 0
    return {"live": live, "size": identity.worker_count()}


@router.get("/v1/info")
async def info(request: Request):
    from hfim_server.api import server
    member, _entry = _who(request)
    fleet = await asyncio.to_thread(_fleet)
    return {"api_version": API_VERSION, "core_identity": identity.core_identity(),
            "server_version": _server_version(), "server_release": server._release(),
            "server_identity": member, "server_name": identity.server_name(),
            "simulators": _simulators(), "sdks": _sdks(), "fleet": fleet,
            "user_base_free_bytes": free_bytes(store().root),
            "limits": {"max_blob_bytes": MAX_BLOB_BYTES,
                       "max_snapshot_files": MAX_SNAPSHOT_FILES},
            "access": _access(), "draining": server._draining()}


def _unmet_requirements(body: Dict[str, Any]) -> List[Dict[str, str]]:
    import fim
    from fim.core.simulator_manifest import core_in_range, sdk_range
    unmet: List[Dict[str, str]] = []
    mine = identity.core_identity()
    if body.get("core_identity") != mine:
        unmet.append({"requirement": "core_identity",
                      "message": f"this Server runs hfim {mine}, the client "
                                 f"{body.get('core_identity')}",
                      "fix": "the same hfim release on both: hfim update, or "
                             "hfim server update by the Server administration"})
    req = body.get("requirements") or {}
    if req.get("core") and not core_in_range(str(req["core"]), fim.__version__):
        unmet.append({"requirement": "core",
                      "message": f"hfim.yaml asks hfim {req['core']}, this Server runs "
                                 f"{fim.__version__}",
                      "fix": "change the core range in hfim.yaml, or ask the Server "
                             "administration for another release"})
    sims = {f"{s['name']}@{s['version']}": s for s in _simulators()}

    def pin_ok(pin: Optional[str], where: str) -> Optional[Dict[str, Any]]:
        if not pin:
            return None
        if pin not in sims:
            unmet.append({"requirement": "simulator",
                          "message": f"{where} pins {pin}, which this Server has not "
                                     f"installed (it has {', '.join(sorted(sims)) or 'none'})",
                          "fix": f"ask the Server administration for {pin}"})
            return None
        return sims[pin]
    pin_ok(req.get("simulator"), "hfim.yaml")
    sdk = req.get("sdk")
    if sdk:
        # A template that compiles with hfim-sdk pins a range of it, read by
        # core's own rule: `hfim-sdk>=1.3,<2`, or the older `hfim-sdk@1.0`
        # for "1.0 or newer".
        want = sdk_range(str(sdk))
        have = _sdks()
        if not any(core_in_range(want, v) for v in have):
            unmet.append({"requirement": "sdk",
                          "message": f"hfim.yaml pins {sdk}, and this Server has "
                                     f"{', '.join('hfim-sdk@' + v for v in have) or 'no hfim-sdk'}",
                          "fix": f"ask the Server administration for {sdk} (hfim server "
                                 "install puts it in the Machine Registry)"})
    default_sim = sims.get(str(req.get("simulator") or "")) or next(iter(sims.values()), None)
    free = free_bytes(store().root)
    if free is not None and int(body.get("snapshot_bytes") or 0) > free:
        unmet.append({"requirement": "free_space",
                      "message": f"the User Base has {free} bytes free, the Snapshot needs "
                                 f"{body.get('snapshot_bytes')}",
                      "fix": "free space in the User Base (hfim runs clean)"})
    if int(body.get("snapshot_files") or 0) > MAX_SNAPSHOT_FILES:
        unmet.append({"requirement": "snapshot_files",
                      "message": f"the Snapshot has {body.get('snapshot_files')} files, at most "
                                 f"{MAX_SNAPSHOT_FILES} are accepted",
                      "fix": "remove files from the campaigns' input set"})
    for c in req.get("campaigns") or []:
        where = c.get("config_path") or c.get("campaign_id") or "a campaign"
        sim = pin_ok(c.get("simulator"), where) or default_sim
        if c.get("runtime") == "docker":
            unmet.append({"requirement": "runtime",
                          "message": f"{where} sets runtime: docker; a Server runs its "
                                     "simulator native",
                          "fix": f"remove runtime: docker from {where} for a Server run"})
        patches = [p for p in c.get("requires_qemu_patches") or []
                   if sim is None or p not in sim.get("qemu_patches", [])]
        if patches:
            unmet.append({"requirement": "qemu_patches",
                          "message": f"{where} needs the QEMU patches {', '.join(patches)}, "
                                     "which this Server's simulator does not carry",
                          "fix": "ask the Server administration for a simulator build "
                                 "with them"})
    return unmet


@router.post("/v1/preflight")
async def preflight(request: Request):
    try:
        body = await request.json()
    except ValueError:
        return problem(400, "bad_json", "the body is not JSON")
    unmet = await asyncio.to_thread(_unmet_requirements, body)
    caps = {}
    for c in (body.get("requirements") or {}).get("campaigns") or []:
        caps[str(c.get("campaign_id"))] = identity.concurrency_cap(int(c.get("harts") or 1))
    return {"ok": not unmet, "unmet": unmet, "concurrency_cap": caps,
            "host_cores": identity.host_cores(), "workers": identity.worker_count()}


# -- blobs and Snapshots -------------------------------------------------------------

@router.post("/v1/blobs/query")
async def blobs_query(request: Request):
    body = await request.json()
    hashes = [str(h) for h in (body or {}).get("hashes") or []]
    s = store()
    try:
        for h in hashes:
            check_digest(h)
    except StoreError as e:
        return _from(e)
    return {"missing": [h for h in hashes if not s.has_blob(h)]}


@router.put("/v1/blobs/{digest}")
async def put_blob(digest: str, request: Request):
    data = await request.body()
    try:
        new = await asyncio.to_thread(store().put_blob, digest, data, MAX_BLOB_BYTES)
    except StoreError as e:
        return _from(e)
    return JSONResponse(status_code=201 if new else 200, content={"stored": digest})


@router.put("/v1/workspaces/{ws}/snapshots/{mhash}")
async def stage(ws: str, mhash: str, request: Request):
    try:
        manifest = await request.json()
        missing = await asyncio.to_thread(store().stage, ws, mhash, manifest)
    except StoreError as e:
        return _from(e)
    except ValueError:
        return problem(400, "bad_json", "the Manifest is not JSON")
    if missing:
        return problem(409, "blobs_missing", "the Server lacks blobs of this Snapshot",
                       "send them, then stage again", missing=missing)
    return JSONResponse(status_code=201, content={"state": "staged"})


# -- Submissions ------------------------------------------------------------------------

def _job_shape(cfg) -> str:
    """One Campaign Job or Injection Jobs, as core's JOB_GRANULARITY says
    for the campaign's backend (gem5: one Campaign Job)."""
    from fim.core import job_granularity
    return job_granularity(cfg)


def _output_dir(run: Path, cfg) -> str:
    """The campaign's output_dir as core resolves it, relative to the Run
    Tree. One outside it is refused: the results are listed, sent and
    deleted through this path."""
    from hfim_server.campaign_config import output_root
    out = output_root(cfg)
    try:
        return str((run / out).resolve().relative_to(run.resolve()))
    except ValueError:
        raise StoreError(400, "unsafe_output_dir",
                         f"output_dir {out} is outside the repository",
                         "give an output_dir inside the repository") from None


def _check_forwarded(env: Dict[str, Any]) -> Optional[JSONResponse]:
    from fim.core.artifacts.inputs import ENVIRONMENT_INPUTS
    for key in sorted(env or {}):
        if key not in ENVIRONMENT_INPUTS:
            return problem(400, "forwarded_env_key",
                           f"{key} is not an Environment Input; only "
                           f"{', '.join(sorted(ENVIRONMENT_INPUTS))} travel to a Server",
                           "unset it, or run locally")
        if key in os.environ:
            return problem(400, "machine_environment",
                           f"{key} is part of this Server's Machine Environment; a "
                           "Submission cannot change it",
                           f"unset {key} on the Local Machine for a run on this Server")
    return None


def _submit(member: str, entry: str, key: Optional[str], body: Dict[str, Any]):
    from fim.core.artifacts.hashing import hash_bytes
    from fim.core.artifacts.records import canonical_json
    from hfim_server.api import server
    L, S = ledger(), store()
    sid = str(body.get("submission_id") or "")
    try:
        check_name("submission", sid)
        ws = check_name("workspace", str(body.get("workspace") or ""))
        mhash = check_digest(str((body.get("snapshot") or {}).get("manifest_hash") or ""))
    except StoreError as e:
        return _from(e)
    if key != sid:
        return problem(400, "idempotency_key", "Idempotency-Key must be the Submission Id")
    body_hash = hash_bytes(canonical_json(body))
    known = L.submission(sid)
    if known is not None:
        if known["member"] != member or known["body_hash"] != body_hash:
            return problem(409, "idempotency_conflict",
                           f"{sid} was submitted with another body",
                           "make a new Submission (hfim run makes a new id)")
        # The client did not get the answer; Redis may not have the Job either.
        deliver(server._queue_client(), L, sid)
        return JSONResponse(status_code=200, content=json.loads(known["answer_json"]))
    if server._draining():
        return problem(503, "server_draining", "the Server is being updated",
                       "retry after the update")
    ok, reason = server._parallel_preconditions_met()
    if not ok:
        return problem(503, "no_live_worker", f"no Submission runs now: {reason}",
                       "ask the Server administration to start the workers")
    # `build` and `golden` (hfim build --on, hfim golden --on): the
    # Preparation Job alone, no Injection Job; what it makes stays here.
    if body.get("command", "run") not in COMMANDS:
        return problem(400, "command_unsupported",
                       f"this Server runs {', '.join(sorted(COMMANDS))} Submissions, "
                       f"not {body.get('command')!r}")
    bad = _check_forwarded(body.get("forwarded_env") or {})
    if bad is not None:
        return bad
    manifest = S.staged(ws, mhash)
    if manifest is None:
        return problem(409, "snapshot_not_staged", "stage the Snapshot first",
                       "PUT /v1/workspaces/{ws}/snapshots/{hash}")
    paths = {f["path"] for f in manifest["files"]}
    camps = body.get("campaigns") or []
    if not camps:
        return problem(400, "no_campaign", "a Submission names at least one campaign")
    ids = []
    planned, inline = [], {}
    import yaml
    for c in camps:
        try:
            cid = check_name("campaign", str(c.get("campaign_id") or ""))
            cfg = safe_rel(str(c.get("config_path") or ""))
        except StoreError as e:
            return _from(e)
        if cid in ids:
            return problem(400, "campaign_id_twice", f"{cid} is named twice")
        ids.append(cid)
        if cfg not in paths:
            return problem(400, "config_not_in_snapshot", f"{cfg} is not in the Snapshot")
        run_cfg = cfg
        data = None
        if c.get("config_inline") is not None:
            if not isinstance(c["config_inline"], dict):
                return problem(400, "bad_inline", "config_inline is one campaign mapping")
            run_cfg = str(Path(cfg).parent / f".hfim-remote-{cid}.yaml")
            inline[run_cfg] = yaml.safe_dump(c["config_inline"], sort_keys=False).encode()
            data = c["config_inline"]
        planned.append({"campaign_id": cid, "config_path": run_cfg, "inline": data})
    taken = L.existing_campaign_ids(ids)
    runs = S.workspace(ws) / "runs"
    for cid in ids:
        if runs.is_dir() and any((d / "results" / cid).exists() for d in runs.iterdir()):
            taken.append(cid)
    if taken:
        return problem(409, "campaign_id_exists", f"{sorted(set(taken))[0]} exists on this "
                       "Server", "make a new Submission (hfim run makes new ids)")
    try:
        run = S.make_run_tree(ws, sid, manifest, inline)
    except OSError as e:
        return problem(507, "no_space", f"the Run Tree could not be written: {e}",
                       "free space in the User Base (hfim runs clean)")
    rows = []
    for p in planned:
        cfg_file = run / p["config_path"]
        # Read as the Server's core resolves it, the way its jobs will. A
        # campaign core refuses keeps the defaults here; its job reports
        # core's reason.
        try:
            from hfim_server.campaign_config import resolve_campaign
            cfg = resolve_campaign(str(cfg_file))
        except Exception:  # noqa: BLE001
            cfg = {}
        try:
            out_dir = _output_dir(run, cfg)
        except StoreError as e:
            shutil.rmtree(run, ignore_errors=True)      # nothing refers to it yet
            return _from(e)
        rows.append({"campaign_id": p["campaign_id"], "config_path": p["config_path"],
                     "output_dir": out_dir, "job_shape": _job_shape(cfg)})
    answer = {"submission_id": sid, "state": "staged",
              "campaigns": [{"campaign_id": r["campaign_id"], "state": "staged"} for r in rows]}
    import sqlite3
    try:
        L.create(sid, member, ws, body_hash, body, answer, entry, rows,
                 job=prepare_job(sid, member))
    except sqlite3.IntegrityError:
        known = L.submission(sid)
        if known and known["body_hash"] == body_hash:
            return JSONResponse(status_code=200, content=json.loads(known["answer_json"]))
        return problem(409, "idempotency_conflict", f"{sid} was submitted with another body")
    # Accepted from here on: a Redis that fails now gets the Job later.
    deliver(server._queue_client(), L, sid)
    return JSONResponse(status_code=201, content=answer)


@router.post("/v1/submissions")
async def submit(request: Request):
    member, entry = _who(request)
    try:
        body = await request.json()
    except ValueError:
        return problem(400, "bad_json", "the body is not JSON")
    return await asyncio.to_thread(_submit, member, entry,
                                   request.headers.get("idempotency-key"), body)


def _owned(request: Request, sid: str):
    member, _ = _who(request)
    sub = ledger().submission(sid)
    if sub is None or sub["member"] != member:
        return None
    return sub


def _view(sub: Dict[str, Any]) -> Dict[str, Any]:
    L = ledger()
    camps = []
    for c in L.campaigns(sub["id"]):
        keys = json.loads(c["keys_json"] or "{}")
        camps.append({"campaign_id": c["campaign_id"], "state": c["state"],
                      "exit_code": c["exit_code"], "reason": c["reason"],
                      "config_path": c["config_path"], "output_dir": c["output_dir"],
                      "job_shape": c["job_shape"], "golden_key": keys.get("golden"),
                      "keys": keys, "harts": c["harts"], "concurrency_cap": c["cap"],
                      "progress": {"submitted": c["injections"], "completed": c["completed"],
                                   "outcomes": json.loads(c["outcomes_json"] or "{}")}})
    return {"submission_id": sub["id"], "state": sub["state"], "reason": sub["reason"],
            "workspace": sub["workspace"], "transport": sub["transport"],
            "created_at": sub["created_at"], "ended_at": sub["ended_at"],
            "campaigns": camps, "jobs": L.jobs(sub["id"])}


@router.get("/v1/submissions")
async def list_submissions(request: Request, limit: int = 50):
    member, _ = _who(request)
    L = ledger()
    out = []
    for s in L.list_submissions(member, max(1, min(limit, 500))):
        out.append({"submission_id": s["id"], "state": s["state"],
                    "campaigns": [{"campaign_id": c["campaign_id"], "state": c["state"]}
                                  for c in L.campaigns(s["id"])]})
    return {"submissions": out}


@router.get("/v1/submissions/{sid}")
async def show(sid: str, request: Request):
    sub = _owned(request, sid)
    if sub is None:
        return problem(404, "not_found", f"no Submission {sid}")
    return _view(sub)


@router.post("/v1/submissions/{sid}/cancel")
async def cancel(sid: str, request: Request):
    sub = _owned(request, sid)
    if sub is None:
        return problem(404, "not_found", f"no Submission {sid}")
    from hfim_server.api.server import LEDGER as legacy
    return {"submission_id": sid, "state": cancel_submission(ledger(), legacy, sid)}


async def _event_stream(sid: str, after: int):
    L = ledger()
    yield b": hello\n\n"
    # A client that already saw the end (its Last-Event-ID is at or past it)
    # gets the end again and the stream closes. Waiting for events after it
    # would send keep-alives forever, and `hfim runs attach` on an ended
    # Submission would hang.
    end = await asyncio.to_thread(L.end_event, sid)
    if end is not None and end["id"] <= after:
        yield (f"id: {end['id']}\nevent: end\n"
               f"data: {json.dumps(end['data'])}\n\n").encode()
        return
    last_beat = time.monotonic()
    while True:
        rows = await asyncio.to_thread(L.events_after, sid, after)
        for e in rows:
            after = e["id"]
            yield (f"id: {e['id']}\nevent: {e['event']}\n"
                   f"data: {json.dumps(e['data'])}\n\n").encode()
            if e["event"] == "end":
                return
        if rows:
            last_beat = time.monotonic()
            continue
        if time.monotonic() - last_beat >= KEEPALIVE_S:
            last_beat = time.monotonic()
            yield b": keep-alive\n\n"
        await asyncio.sleep(0.25)


@router.get("/v1/submissions/{sid}/events")
async def events(sid: str, request: Request):
    sub = _owned(request, sid)
    if sub is None:
        return problem(404, "not_found", f"no Submission {sid}")
    raw = request.headers.get("last-event-id") or "0"
    try:
        after = int(raw)
    except ValueError:
        after = 0
    return StreamingResponse(_event_stream(sid, after), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


def _campaign_dir(sub: Dict[str, Any], cid: str) -> Optional[Path]:
    c = ledger().campaign(cid)
    if c is None or c["submission_id"] != sub["id"] or c["deleted"]:
        return None
    run = store().run_tree(sub["workspace"], sub["id"])
    d = run / c["output_dir"] / cid
    return d if d.is_dir() and _inside(d, run) else None


def _inside(path: Path, root: Path) -> bool:
    """Whether `path`, with every symlink on the way followed, is under
    `root`. A campaign's own commands write there and can make links."""
    try:
        return path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError):
        return False


@router.get("/v1/submissions/{sid}/campaigns/{cid}/manifest")
async def campaign_manifest(sid: str, cid: str, request: Request):
    sub = _owned(request, sid)
    d = _campaign_dir(sub, cid) if sub else None
    if d is None:
        return problem(404, "not_found", f"no results of campaign {cid}")
    files = await asyncio.to_thread(Store.campaign_files, d)
    ledger().set_campaign(cid, manifest_served=1)
    c = ledger().campaign(cid)
    return {"campaign_id": cid, "output_dir": c["output_dir"],
            "manifest_hash": campaign_manifest_hash(files), "files": files}


@router.get("/v1/submissions/{sid}/campaigns/{cid}/files/{rel:path}")
async def campaign_file(sid: str, cid: str, rel: str, request: Request):
    sub = _owned(request, sid)
    d = _campaign_dir(sub, cid) if sub else None
    if d is None:
        return problem(404, "not_found", f"no results of campaign {cid}")
    try:
        path = d / safe_rel(rel)
    except StoreError as e:
        return _from(e)
    if not path.is_file() or path.is_symlink() or not _inside(path, d):
        return problem(404, "not_found", rel)
    size = path.stat().st_size
    start = 0
    rng = request.headers.get("range") or ""
    if rng.startswith("bytes="):
        try:
            start = int(rng[6:].split("-")[0] or 0)
        except ValueError:
            start = 0
        if start >= size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})

    def chunks():
        with open(path, "rb") as fh:
            fh.seek(start)
            while True:
                b = fh.read(1 << 20)
                if not b:
                    return
                yield b
    headers = {"Content-Length": str(size - start)}
    if start:
        headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"
    return StreamingResponse(chunks(), status_code=206 if start else 200,
                             media_type="application/octet-stream", headers=headers)


@router.get("/v1/submissions/{sid}/log")
async def submission_log(sid: str, request: Request):
    sub = _owned(request, sid)
    if sub is None:
        return problem(404, "not_found", f"no Submission {sid}")
    p = store().log_path(sid)
    data = p.read_bytes() if p.is_file() else b""
    return Response(content=data, media_type="text/plain")


@router.delete("/v1/submissions/{sid}/results")
async def delete_results(sid: str, request: Request, campaign: str = "", manifest_hash: str = ""):
    sub = _owned(request, sid)
    d = _campaign_dir(sub, campaign) if sub else None
    if d is None:
        return problem(404, "not_found", f"no results of campaign {campaign}")
    current = campaign_manifest_hash(await asyncio.to_thread(Store.campaign_files, d))
    if current != manifest_hash:
        return problem(409, "manifest_changed",
                       "the Server copy differs from the one fetched; nothing was removed",
                       f"hfim runs fetch {sid}, then clean again")
    await asyncio.to_thread(shutil.rmtree, d)
    ledger().set_campaign(campaign, deleted=1)
    return {"deleted": campaign}


def _goldens(member: str, ws: str) -> Dict[str, Any]:
    """The Goldens kept in one Workspace of this Member (golden/<benchmark>/
    <key>/, hfim's WorkspaceArtifactStore), each with its size and the
    campaigns of this Member's Submissions that ran against it."""
    root = store().workspace(ws) / "golden"
    uses: Dict[str, List[Dict[str, Any]]] = {}
    L = ledger()
    mine = [s for s in L.list_submissions(member, 10000) if s["workspace"] == ws]
    if not mine:
        return {"workspace": ws, "goldens": []}
    for sub in mine:
        for c in L.campaigns(sub["id"]):
            key = json.loads(c["keys_json"] or "{}").get("golden")
            if key:
                uses.setdefault(key, []).append({
                    "campaign_id": c["campaign_id"], "submission_id": sub["id"],
                    "command": json.loads(sub["body_json"]).get("command", "run"),
                    "config_path": c["config_path"], "state": c["state"],
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(sub["created_at"]))})
    out = []
    if root.is_dir():
        for bench in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for d in sorted(p for p in bench.iterdir() if p.is_dir() and not p.name.startswith(".")):
                size = sum(f.stat().st_size for f in d.rglob("*")
                           if f.is_file() and not f.is_symlink())
                out.append({"benchmark": bench.name, "key": d.name, "bytes": size,
                            "published": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                       time.gmtime(d.stat().st_mtime)),
                            "campaigns": uses.get(d.name, [])})
    return {"workspace": ws, "goldens": out}


@router.get("/v1/workspaces/{ws}/goldens")
async def goldens(ws: str, request: Request):
    member, _ = _who(request)
    try:
        check_name("workspace", ws)
    except StoreError as e:
        return _from(e)
    return await asyncio.to_thread(_goldens, member, ws)


@router.put("/v1/notify")
async def put_notify(request: Request):
    from hfim_server.v1.notify import check_target
    member, _ = _who(request)
    try:
        target = check_target(await request.json())
    except ValueError as e:
        return problem(400, "bad_notify", str(e))
    ledger().set_notify(member, target)
    return {"ok": True, "member": member, "kinds": sorted(target)}
