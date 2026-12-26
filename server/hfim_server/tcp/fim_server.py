# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM TCP Server
==============
Runs as the simulation user (enrique) on the remote machine.
Protocol: newline-delimited JSON over raw TCP (no websockets dep).

Usage:
    .venv/bin/python3 hfim_server/tcp/fim_server.py

Client → Server (one JSON object per line):
    {"action": "list_configs"}
    {"action": "list_results"}
    {"action": "get_result",    "name": "mmult_20260420_..."}
    {"action": "list_elfs"}
    {"action": "status"}
    {"action": "start",         "config": "mmult.yaml"}
    {"action": "start_custom",  "elf": "/srv/fim-uploads/x.elf", ...}
    {"action": "golden",        "benchmark": "mmult"}
    {"action": "stop"}

Server → Client (one JSON object per line):
    {"type": "welcome", ...}
    {"type": "status",  "state": "idle|running", "campaign": "...", "clients": N}
    {"type": "configs", "items": [...]}
    {"type": "elfs",    "items": [...]}
    {"type": "results", "items": [...]}
    {"type": "result_detail", "name": "...", "faults": [...], "meta": {...}}
    {"type": "log",     "line": "..."}
    {"type": "summary", "campaign": "...", "total": N, "outcomes": {...}}
    {"type": "queued",  ...}
    {"type": "stopped"}
    {"type": "error",   "message": "..."}
"""

import asyncio
import collections
import csv
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
FIM_ROOT     = Path(__file__).resolve().parent.parent.parent

# Launched as a script (`python hfim_server/tcp/fim_server.py`), the repo root is
# NOT on sys.path, so the parallel bridge's lazy `import hfim_server.api...` raised
# ModuleNotFoundError inside the running coroutine -- a failure the script-form
# launch hid until a parallel campaign actually ran. Put the repo root on the
# path up front so `import fim.*` works regardless of launch form (script or
# `-m`), and a fresh checkout doesn't trip over it.
if str(FIM_ROOT) not in sys.path:
    sys.path.insert(0, str(FIM_ROOT))
CONFIGS_DIR  = FIM_ROOT / "fim" / "configs"
RESULTS_DIR  = FIM_ROOT / "results"
GOLDEN_DIR   = FIM_ROOT / "golden"
UPLOADS_DIR  = Path("/srv/fim-uploads")
PYTHON       = str(FIM_ROOT / ".venv" / "bin" / "python3")
RUN_CAMPAIGN = str(FIM_ROOT / "fim" / "scripts" / "run_campaign.py")
RUN_GOLDEN   = str(FIM_ROOT / "fim" / "scripts" / "run_golden.py")

# Loopback by default: this protocol has no authentication, so anything that
# can reach the port can start campaigns and read results. The Go client
# reaches it through an ssh tunnel, which lands on loopback anyway. Set
# FIM_TCP_HOST=0.0.0.0 only where something else fences the port (the
# Dockerfile does, since the container's port is published to loopback).
HOST = os.environ.get("FIM_TCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("FIM_TCP_PORT", "8765"))

# ---------------------------------------------------------------------------
# Global state
# ---------------------------------------------------------------------------
clients: set = set()                          # asyncio.StreamWriter set
campaign_proc  = None
campaign_state = "idle"
campaign_name  = ""
queue: asyncio.Queue = asyncio.Queue()

# Session log buffer - last 500 lines, replayed to reconnecting clients
LOG_BUFFER_SIZE = 500
log_buffer: collections.deque = collections.deque(maxlen=LOG_BUFFER_SIZE)

# ---------------------------------------------------------------------------
# Distributed-path bridge
# ---------------------------------------------------------------------------
# The TCP server (this file) is the path the Go client actually reaches over
# the reverse-ssh tunnel. A `campaign` action is routed to the queue/expander
# fleet instead of an inline run_campaign.py subprocess so the parallel backend
# runs end-to-end from the real client.
#
# Distributed is the DEFAULT. But the parallel path has hard dependencies the
# inline path does not -- Redis reachable, the persistent ledger enabled
# (FIM_PERSIST=1 + a writable shared FIM_DB_PATH), and at least one live worker
# in the consumer group. If any of those is missing the campaign hangs forever
# (no worker ever closes the count, so no `done` frame is relayed). Rather than
# turn that landmine into the default, _want_parallel() defaults on but
# _parallel_preconditions_met() preflights the dependencies and the dispatcher
# falls back to the inline path (loudly) when they are not satisfied.
#
# FIM_PARALLEL=0 forces inline as an explicit operator override (rollback).

# Worker liveness. `idle` is the ms since the consumer's last XREADGROUP, NOT a
# liveness signal: a worker grinding one slow injection (QEMU campaigns routinely
# exceed 30s per inject) does not read again until it finishes, so its idle climbs
# while it is very much alive. Judging that worker "dead" would fail the
# preflight and silently run the next campaign inline. So liveness is:
#   pending > 0  -> alive (the consumer is holding/working a claimed job), OR
#   idle < bound -> alive (recently polled, just waiting for work).
# A truly dead worker has pending == 0 (its claims were XACKed or it never claimed)
# AND a climbing idle. The bound only needs to cover the worker's block interval
# plus slack; 60s is generous against the 5s XREADGROUP block.
_WORKER_LIVE_IDLE_MS = 60000


def _want_parallel() -> bool:
    """Operator intent. Distributed by default; FIM_PARALLEL=0/false/no opts
    out. Whether the parallel path is actually usable is a separate question
    answered by _parallel_preconditions_met()."""
    return os.environ.get("FIM_PARALLEL", "1").strip().lower() not in (
        "0", "false", "no", "",
    )


def _parallel_preconditions_met() -> tuple:
    """Preflight the parallel path's hard dependencies. Returns (ok, reason).
    reason is a short human string naming the first missing precondition, or ""
    when everything checks out. Any failure means the dispatcher should fall
    back to the inline path rather than hang the client.

    Checks, in order: ledger enabled (FIM_PERSIST + writable DB), Redis
    reachable (PING), and at least one live worker in the consumer group."""
    from hfim_server.api.db import Ledger  # noqa: PLC0415

    if not Ledger.from_env().enabled:
        return False, "ledger disabled (FIM_PERSIST!=1 or unwritable FIM_DB_PATH)"

    try:
        from hfim_server.worker.agent import (  # noqa: PLC0415
            GROUP,
            JOBS_STREAM,
            redis_from_env,
        )
        client = redis_from_env()
        client.ping()
    except Exception as e:  # noqa: BLE001
        return False, f"redis unreachable ({e})"

    try:
        consumers = client.xinfo_consumers(JOBS_STREAM, GROUP)
    except Exception as e:  # noqa: BLE001
        # No stream/group yet means no worker has ever started against it.
        return False, f"no worker fleet (consumer group absent: {e})"

    live = [c for c in consumers if _consumer_alive(c)]
    if not live:
        return False, f"no live worker (group has {len(consumers)} stale)"

    return True, ""


def _consumer_alive(c: dict) -> bool:
    """A consumer is alive if it has polled recently (idle < bound), or is
    holding a job (pending > 0, i.e. working a claimed injection) with idle
    still under the reclaim threshold. idle alone is not liveness: a worker
    busy on a slow injection has high idle but is alive. But a consumer whose
    pending entries sat idle past the reclaim threshold is dead (its jobs are
    up for XAUTOCLAIM) and must not keep the preflight green.
    See _WORKER_LIVE_IDLE_MS."""
    from hfim_server.worker.agent import RECLAIM_IDLE_MS  # noqa: PLC0415

    pending = int(c.get("pending", c.get(b"pending", 0)) or 0)
    idle = int(c.get("idle", c.get(b"idle", 0)) or 0)
    if idle < _WORKER_LIVE_IDLE_MS:
        return True
    return pending > 0 and idle < RECLAIM_IDLE_MS


def _safe_name(name: str) -> bool:
    """A client-supplied config/result name must be a bare file name: no path
    separators, no '..', not empty, not hidden. Stops start/get_result from
    reading outside CONFIGS_DIR / RESULTS_DIR."""
    if not isinstance(name, str) or not name or name.startswith("."):
        return False
    if "/" in name or "\\" in name or "\x00" in name or ".." in name:
        return False
    return True

# ---------------------------------------------------------------------------
# Send / broadcast helpers
# ---------------------------------------------------------------------------
async def send(writer: asyncio.StreamWriter, msg: dict):
    try:
        writer.write((json.dumps(msg) + "\n").encode())
        await writer.drain()
    except Exception:
        pass

async def broadcast(msg: dict):
    for w in list(clients):
        await send(w, msg)

async def broadcast_log(line: str):
    line = line.rstrip()
    log_buffer.append(line)
    await broadcast({"type": "log", "line": line})

async def broadcast_status():
    await broadcast({"type": "status", "state": campaign_state,
                     "campaign": campaign_name, "clients": len(clients)})

# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------
def list_configs() -> list:
    return sorted(
        f.name for f in CONFIGS_DIR.glob("*.yaml")
        if f.name != "template.yaml"
    )

# e_machine value → arch name mapping (fixed, not user-configurable)
ARCH_NAMES = {
    0xF3: "riscv64",    # EM_RISCV
    0xB7: "aarch64",    # EM_AARCH64
    0x03: "x86",        # EM_386
    0x3E: "x86_64",     # EM_X86_64
    0x28: "arm",        # EM_ARM
    0x08: "mips",       # EM_MIPS
}

TOOLCHAINS_PATH = CONFIGS_DIR / "toolchains.json"
# Host-aware toolchain config selection. The repo
# ships a Mac-default toolchains.json (Homebrew paths) plus a
# toolchains.remote.json with Linux paths for the deployed server.
# Loader picks the platform-appropriate one when both exist - Linux
# host prefers .remote.json, mac/other falls back to default.
TOOLCHAINS_REMOTE_PATH = CONFIGS_DIR / "toolchains.remote.json"

def _load_toolchains() -> dict:
    """Load toolchain config from fim/configs/toolchains[.remote].json.

    On Linux hosts (the deployed server target), prefer
    toolchains.remote.json when it exists - the default
    toolchains.json carries Mac/Homebrew paths suitable only for
    developer workstations. Same behaviour on every host: pick the
    file that points at binaries that actually exist on this host.
    """
    import sys
    candidates = []
    if sys.platform.startswith("linux") and TOOLCHAINS_REMOTE_PATH.exists():
        candidates.append(TOOLCHAINS_REMOTE_PATH)
    candidates.append(TOOLCHAINS_PATH)
    for path in candidates:
        if path.exists():
            with open(path) as f:
                return json.load(f)
    return {}

def _save_toolchains(toolchains: dict) -> None:
    """Save toolchain config to fim/configs/toolchains.json."""
    with open(TOOLCHAINS_PATH, "w") as f:
        json.dump(toolchains, f, indent=2)

def detect_elf_arch(elf_path: str) -> dict:
    """Read ELF e_machine field and return toolchain profile from toolchains.json."""
    try:
        with open(elf_path, "rb") as f:
            f.seek(0x12)
            e_machine = int.from_bytes(f.read(2), "little")
        arch_name = ARCH_NAMES.get(e_machine)
        if arch_name is None:
            return {"error": f"unknown ELF architecture: e_machine=0x{e_machine:x}"}
        toolchains = _load_toolchains()
        profile = toolchains.get(arch_name)
        if profile is None:
            return {"name": arch_name, "error": f"no toolchain configured for {arch_name} - add it to {TOOLCHAINS_PATH}"}
        result = dict(profile)
        result["name"] = arch_name
        return result
    except Exception as e:
        return {"error": str(e)}

def list_sections(elf_path: str) -> list:
    """Return ELF sections with name, address, size using pyelftools."""
    try:
        from elftools.elf.elffile import ELFFile
        sections = []
        with open(elf_path, "rb") as f:
            elf = ELFFile(f)
            for sec in elf.iter_sections():
                if sec["sh_size"] == 0:
                    continue
                # Only include allocatable sections (SHF_ALLOC = 0x2)
                if not (sec["sh_flags"] & 0x2):
                    continue
                sections.append({
                    "name":  sec.name,
                    "start": hex(sec["sh_addr"]),
                    "end":   hex(sec["sh_addr"] + sec["sh_size"]),
                    "size":  sec["sh_size"],
                })
        return sections
    except Exception as e:
        return [{"error": str(e)}]

def list_variables(elf_path: str) -> list:
    """Return global/static variables from ELF DWARF info: name, address, size, type."""
    try:
        from fim.utils.elf_parser import ELFParser
        parser = ELFParser(elf_path)
        if not parser.has_dwarf_info():
            # Fallback: list .data/.bss symbols without type info
            symbols = parser.get_all_symbols()
            data_start, data_end = 0, 0
            bss_start, bss_end = 0, 0
            try:
                ds, de = parser.get_section_info(".data")
                data_start, data_end = ds, ds + de
            except Exception:
                pass
            try:
                bs, be = parser.get_section_info(".bss")
                bss_start, bss_end = bs, bs + be
            except Exception:
                pass
            result = []
            for name, addr in symbols.items():
                if name.startswith("_") or name.startswith("$"):
                    continue
                in_data = data_start <= addr < data_end
                in_bss = bss_start <= addr < bss_end
                if in_data or in_bss:
                    result.append({
                        "name": name,
                        "address": hex(addr),
                        "size": 0,
                        "type": "(no DWARF - compile with -g)",
                    })
            return result
        variables = parser.get_all_variables()
        return [
            {
                "name": name,
                "address": hex(info["address"]),
                "size": info["size"],
                "type": info.get("type", "unknown"),
            }
            for name, info in sorted(variables.items())
            if not name.startswith("_")
        ]
    except Exception as e:
        return [{"error": str(e)}]


def list_benchmarks() -> list:
    """List benchmark directories that have source code (main.c or Cargo.toml)."""
    benchmarks_dir = FIM_ROOT / "benchmarks"
    found = []
    if not benchmarks_dir.exists():
        return found
    for bench in sorted(benchmarks_dir.iterdir()):
        if not bench.is_dir() or bench.name in ("template", "uploads"):
            continue
        entry = {"name": bench.name, "path": str(bench), "lang": None, "has_elf": {}}

        # Detect language
        if (bench / "main.c").exists():
            entry["lang"] = "c"
            entry["source"] = "main.c"
        elif (bench / "Cargo.toml").exists():
            entry["lang"] = "rust"
            entry["source"] = "src/main.rs"
        elif list(bench.glob("*.c")):
            entry["lang"] = "c"
            entry["source"] = list(bench.glob("*.c"))[0].name
        else:
            continue  # skip dirs without recognizable source

        # Check for fim.yaml (observable outputs config)
        entry["has_config"] = (bench / "fim.yaml").exists()

        # Check which arch ELFs already exist
        build_dir = bench / "build"
        if build_dir.exists():
            for elf in build_dir.glob("*.elf"):
                # Extract arch from filename: name_riscv64.elf → riscv64
                parts = elf.stem.rsplit("_", 1)
                if len(parts) == 2:
                    entry["has_elf"][parts[1]] = str(elf)

        found.append(entry)
    return found


def list_elfs() -> list:
    found = []
    if UPLOADS_DIR.exists():
        for f in sorted(UPLOADS_DIR.glob("*.elf")):
            found.append({"path": str(f), "label": f"[uploads] {f.name}"})
    benchmarks_dir = FIM_ROOT / "benchmarks"
    if benchmarks_dir.exists():
        for bench in sorted(benchmarks_dir.iterdir()):
            if not bench.is_dir() or bench.name in ("template", "uploads"):
                continue
            for f in sorted(bench.rglob("*.elf")):
                found.append({"path": str(f), "label": f"[{bench.name}] {f.name}"})
    return found

def list_results() -> list:
    if not RESULTS_DIR.exists():
        return []
    entries = []
    for d in sorted(RESULTS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        meta_path = d / "metadata.json"
        csv_path  = d / "injections.csv"
        entry = {"name": d.name, "outcomes": {}, "total": 0, "benchmark": ""}
        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text())
                entry["benchmark"] = meta.get("benchmark", "")
                stats = meta.get("statistics", {})
                entry["total"] = stats.get("total", 0)
                # Vocabulary comes from the classifier enum.
                from fim.analysis.classifier import SUMMARY_OUTCOME_ORDER, Outcome
                _keys = [k for k in SUMMARY_OUTCOME_ORDER if k != Outcome.UNKNOWN.value]
                for k in _keys:
                    c = stats.get(k, {})
                    cnt = c.get("count", 0) if isinstance(c, dict) else 0
                    if cnt:
                        entry["outcomes"][k] = cnt
            except Exception:
                pass
        elif csv_path.exists():
            try:
                from hfim_server.csv_fields import raise_injections_field_limit
                raise_injections_field_limit()
                with open(csv_path) as f:
                    for row in csv.DictReader(f):
                        o = row.get("outcome", "unknown")
                        entry["outcomes"][o] = entry["outcomes"].get(o, 0) + 1
                        entry["total"] += 1
            except Exception:
                pass
        if entry["total"] > 0:
            entries.append(entry)
    return entries[:50]

def get_result_detail(name: str) -> dict:
    if not _safe_name(name):
        return {}
    d = RESULTS_DIR / name
    if not d.exists():
        return {}
    meta = {}
    meta_path = d / "metadata.json"
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
        except Exception:
            pass
    faults = []
    csv_path = d / "injections.csv"
    if csv_path.exists():
        try:
            from hfim_server.csv_fields import raise_injections_field_limit
            raise_injections_field_limit()
            with open(csv_path) as f:
                for row in csv.DictReader(f):
                    faults.append({
                        "id":       row.get("injection_id", ""),
                        "target":   row.get("target_name", ""),
                        "type":     row.get("target_type", ""),
                        "original": row.get("original_value", ""),
                        "faulty":   row.get("faulty_value", ""),
                        "bit":      row.get("bit_position", ""),
                        "outcome":  row.get("outcome", ""),
                        "sdc":      row.get("sdc_details", ""),
                        "time":     row.get("execution_time", ""),
                    })
        except Exception:
            pass
    return {"name": name, "meta": meta, "faults": faults}

def _write_custom_config(payload: dict) -> str:
    """Write a campaign config for a start_custom/batch request.

    Built as a dict and serialized with yaml.safe_dump: every value here comes
    from the client, and pasting them into YAML text let a crafted value (a
    quote, a newline) inject arbitrary config keys. Numbers are coerced to int
    and rejected (ValueError) if they are not numbers."""
    import yaml  # noqa: PLC0415

    elf         = str(payload.get("elf", ""))
    ttype       = str(payload.get("target_type", "memory"))
    seed        = int(payload.get("seed", 42))
    n           = int(payload.get("num_injections", 10))
    chk         = str(payload.get("checkpoint", "main"))
    num_workers = max(1, int(payload.get("num_workers", 1)))
    if ttype not in ("memory", "register"):
        raise ValueError(f"unsupported target_type: {ttype!r}")

    # Detect arch from ELF to pick correct QEMU/GDB from toolchains.json
    # Fallbacks are generic - override in toolchains.json per deployment:
    #                  cpu="c906fdv"
    arch = detect_elf_arch(elf) if elf else {}
    qemu_path = arch.get("qemu_path", "qemu-system-riscv64")
    gdb_path  = arch.get("gdb_path",  "gdb")
    cpu       = arch.get("cpu",       "rv64")
    machine   = arch.get("machine",   "virt")

    bench = Path(elf).stem
    cfg: dict = {
        "benchmark": bench,
        "elf_path": elf,
        "seed": seed,
        "num_injections": n,
        "num_workers": num_workers,
        "fault_model": "single_bit_flip",
        "target_types": [ttype],
    }
    if ttype == "memory":
        mem_start = str(payload.get("memory_start", "0x80000000"))
        mem_end   = str(payload.get("memory_end",   "0x80010000"))
        # If a section name was given, resolve it from the ELF
        section = payload.get("memory_section", "")
        if section and elf:
            for sec in list_sections(elf):
                if sec.get("name") == section:
                    mem_start = sec["start"]
                    mem_end   = sec["end"]
                    break
        cfg["memory_start"] = mem_start
        cfg["memory_end"] = mem_end
        cfg["memory_access_size"] = 4
    else:
        regs = payload.get("target_registers", ["x10"])
        if not isinstance(regs, list):
            regs = [regs]
        cfg["target_registers"] = [str(r) for r in regs]
    cfg.update({
        "injection_mode": "icount",
        "checkpoint_locations": [chk],
        "gdb_port": 1234,
        "qmp_port": 4444,
        "timeout": 30,
        "output_dir": "results",
        "qemu_path": qemu_path,
        "gdb_path": gdb_path,
        "qemu_cpu": cpu,
        "qemu_machine": machine,
    })

    def _vars(items) -> list:
        out = []
        for v in items or []:
            if not isinstance(v, dict):
                continue
            entry = {"name": str(v.get("name", ""))}
            if v.get("type"):
                entry["type"] = str(v["type"])
            # name-only entries get their type from DWARF at runtime
            out.append(entry)
        return out

    ovars = payload.get("observable_vars", [])
    if ovars:
        cfg["observable_outputs"] = {"comparison": "exact",
                                     "variables": _vars(ovars)}
    else:
        # Auto-read fim.yaml from benchmark directory if it exists
        # Extract benchmark name from ELF: mmult_riscv64.elf → mmult
        bench_name = Path(elf).stem
        for suffix in ("_riscv64", "_aarch64", "_arm"):
            bench_name = bench_name.removesuffix(suffix)
        fim_yaml_path = FIM_ROOT / "benchmarks" / bench_name / "fim.yaml"
        if fim_yaml_path.exists():
            try:
                with open(fim_yaml_path) as f:
                    fim_cfg = yaml.safe_load(f)
                if fim_cfg and "observable_outputs" in fim_cfg:
                    obs = fim_cfg["observable_outputs"]
                    variables = _vars(obs.get("variables", []))
                    if variables:
                        cfg["observable_outputs"] = {
                            "comparison": str(obs.get("comparison", "exact")),
                            "variables": variables,
                        }
            except Exception:
                pass  # skip if fim.yaml is malformed
    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".yaml", delete=False,
        dir=str(FIM_ROOT / "fim" / "configs"),
        prefix=f"custom_{bench}_"
    )
    yaml.safe_dump(cfg, tmp, sort_keys=False)
    tmp.close()
    return tmp.name

# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
async def _run_subprocess(cmd: list, tag: str) -> int:
    """Run a subprocess, stream output, return exit code (0 = success)."""
    global campaign_proc, campaign_state, campaign_name
    campaign_state = "running"
    campaign_name  = tag
    log_buffer.clear()
    await broadcast_status()
    await broadcast_log(f"=== {tag} ===")
    rc = 1  # default to failure
    try:
        campaign_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=str(FIM_ROOT),
        )
        async for raw in campaign_proc.stdout:
            await broadcast_log(raw.decode(errors="replace"))
        await campaign_proc.wait()
        rc = campaign_proc.returncode
        await broadcast_log(f"=== finished (exit {rc}) ===")
        if "golden" not in tag.lower():
            await _broadcast_summary_and_detail(tag.split()[0])
    except asyncio.CancelledError:
        if campaign_proc and campaign_proc.returncode is None:
            campaign_proc.terminate()
        await broadcast_log("=== stopped ===")
        raise
    except Exception as e:
        await broadcast({"type": "error", "message": str(e)})
    finally:
        campaign_proc  = None
        campaign_state = "idle"
        campaign_name  = ""
        await broadcast_status()
    return rc

async def _broadcast_summary_and_detail(prefix: str):
    if not RESULTS_DIR.exists():
        return
    matches = sorted(RESULTS_DIR.glob(f"{prefix}_*"), reverse=True)
    if not matches:
        return
    name   = matches[0].name
    detail = get_result_detail(name)
    meta   = detail.get("meta", {})
    stats  = meta.get("statistics", {})
    outcomes = {
        k: v.get("count", 0) if isinstance(v, dict) else 0
        for k, v in stats.items()
        if isinstance(v, (dict, int)) and k not in ("total", "dmr_effectiveness")
    }
    await broadcast({
        "type": "summary",
        "campaign": name,
        "total": stats.get("total", 0),
        "outcomes": {k: v for k, v in outcomes.items() if v},
    })
    await broadcast({"type": "result_detail", **detail})

def _merged_tally(out_dir: str) -> "tuple[dict[str, int], int]":
    """The outcome counts and the row count of a consolidated campaign."""
    from fim.analysis.csv_io import ensure_injections_field_limit  # noqa: PLC0415
    ensure_injections_field_limit()
    with open(os.path.join(out_dir, "injections.csv"), newline="") as fh:
        tally = collections.Counter((row.get("outcome") or "unknown").strip()
                        for row in csv.DictReader(fh))
    return dict(tally), sum(tally.values())


async def _run_parallel_campaign(cfg_path: str) -> int:
    """Route a campaign through the queue/expander fleet and relay
    the worker `results` stream back over the existing broadcast protocol.

    Mirrors the FastAPI gateway's parallel branch so both front doors enqueue
    identical jobs and consume the same terminal `done` frame: read
    num_injections, pre-create the SHARED output tree once (the concurrent-
    makedirs EACCES fix), expand into per-index jobs, XADD them, then tail
    `results` filtered by this campaign id, rebroadcasting each line and
    returning on the single `done` frame the closing worker emits after
    consolidation. Blocking Redis calls run in a thread so the event loop and
    other clients stay responsive."""
    global campaign_proc, campaign_state, campaign_name
    import uuid  # noqa: PLC0415
    import yaml  # noqa: PLC0415
    from hfim_server.api import expander  # noqa: PLC0415
    from hfim_server.api.db import Ledger  # noqa: PLC0415
    from hfim_server.worker.agent import (  # noqa: PLC0415
        RESULTS_STREAM,
        default_work_root,
        redis_from_env,
    )

    cid = uuid.uuid4().hex[:12]
    tag = Path(cfg_path).stem
    campaign_state = "running"
    campaign_name = tag
    log_buffer.clear()
    await broadcast_status()
    await broadcast_log(f"=== {tag} (parallel {cid}) ===")

    from hfim_server.campaign_config import (  # noqa: PLC0415
        injection_count, output_root, resolve_campaign)
    try:
        cfg = resolve_campaign(cfg_path)
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "error", "message": f"parallel: config invalid: {e}"})
        campaign_state, campaign_name = "idle", ""
        await broadcast_status()
        return 2
    count = injection_count(cfg)
    if count <= 0:
        await broadcast({"type": "error",
                         "message": f"parallel: num_injections is {count}"})
        campaign_state, campaign_name = "idle", ""
        await broadcast_status()
        return 2

    # Gateway-owned config copy so a client cannot delete it under the fleet,
    # with the ELF/golden/faultlist it names frozen next to it (same helper as
    # the FastAPI gateway) so a later rebuild cannot change queued injections.
    from hfim_server.api.snapshot import snapshot_inputs  # noqa: PLC0415
    work_root = default_work_root()
    campaign_dir = os.path.join(work_root, "campaigns", cid)
    os.makedirs(campaign_dir, exist_ok=True)
    owned_config = snapshot_inputs(cfg_path, campaign_dir)

    # Pre-create the shared output tree ONCE -- N workers racing makedirs on it
    # lost index 0 with EACCES live, leaving the campaign stuck at N-1/N.
    out_root = output_root(cfg)
    shared_out = os.path.join(out_root, cid, "injections")
    os.makedirs(shared_out, exist_ok=True)

    # Record the submit row BEFORE fan-out. Completion is detected by the
    # worker that closes the count via record_run_and_check_complete, which
    # returns True only when completed >= submitted AND submitted > 0. With no
    # submit row, submitted is 0, NO worker ever decides it is last,
    # consolidation never fires, and the client hangs forever. The ledger MUST
    # be the SAME persistent DB the workers use (FIM_PERSIST=1 + matching
    # FIM_DB_PATH) or the cross-process count cannot be seen.
    ledger = Ledger.from_env()
    if ledger.enabled:
        ledger.record_submit(cid, "tcp", owned_config, submitted=count)
    else:
        await broadcast_log(
            "WARNING: ledger disabled (FIM_PERSIST!=1); parallel completion "
            "cannot be detected -- set FIM_PERSIST=1 on server and workers")

    client = redis_from_env()
    jobs = expander.expand(cid, count, owned_config)
    n = await asyncio.to_thread(expander.enqueue_batch, client, jobs)
    await broadcast_log(f"queued {n} injections to the worker fleet")

    loop = asyncio.get_running_loop()
    frames: asyncio.Queue = asyncio.Queue()

    def _tail() -> None:
        """Blocking tail of the results stream; hands frames to the loop."""
        last_id = "0"
        while True:
            resp = client.xread({RESULTS_STREAM: last_id}, count=200, block=2000)
            if not resp:
                continue
            for _stream, entries in resp:
                for msg_id, fields in entries:
                    last_id = msg_id
                    jid = fields.get(b"job_id") or fields.get("job_id")
                    jid = jid.decode() if isinstance(jid, bytes) else jid
                    if jid != cid:
                        continue
                    raw = fields.get(b"result") or fields.get("result")
                    raw = raw.decode() if isinstance(raw, bytes) else raw
                    try:
                        payload = json.loads(raw)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    loop.call_soon_threadsafe(frames.put_nowait, payload)
                    if payload.get("event") == "done":
                        return

    tail_task = asyncio.create_task(asyncio.to_thread(_tail))
    rc = 0
    try:
        while True:
            payload = await frames.get()
            if payload.get("event") == "done":
                rc = int(payload.get("rc", 0))
                break
            line = payload.get("line")
            if line is not None:
                await broadcast_log(line)
        await tail_task
        await broadcast_log(f"=== finished (exit {rc}) ===")
        if rc == 0:
            # The parallel path writes <out>/<cid>/injections.csv, NOT the
            # inline RESULTS_DIR/{tag}_{ts}/ layout _broadcast_summary_and_detail
            # globs. The worker that closed the campaign consolidated it with
            # its configuration; doing it again here without one would replace
            # its results.txt, report.tsv and metadata.json with poorer ones.
            tally, total = _merged_tally(os.path.join(out_root, cid))
            await broadcast({
                "type": "summary",
                "campaign": f"{tag}_{cid}",
                "total": total,
                "outcomes": {k: v for k, v in tally.items() if v},
            })
    except asyncio.CancelledError:
        tail_task.cancel()
        await broadcast_log("=== stopped ===")
        raise
    except Exception as e:  # noqa: BLE001
        await broadcast({"type": "error", "message": str(e)})
        rc = 1
    finally:
        campaign_state, campaign_name = "idle", ""
        await broadcast_status()
    return rc


async def queue_worker():
    while True:
        action, payload = await queue.get()
        try:
            if action == "campaign":
                use_parallel = _want_parallel()
                if use_parallel:
                    ok, reason = await asyncio.to_thread(_parallel_preconditions_met)
                    if not ok:
                        use_parallel = False
                        await broadcast_log(
                            f"parallel path unavailable ({reason}); "
                            f"falling back to inline run")
                if use_parallel:
                    await _run_parallel_campaign(payload)
                else:
                    await _run_subprocess([PYTHON, RUN_CAMPAIGN, payload], Path(payload).stem)
            elif action == "custom":
                elf = payload.get("elf", "")
                elf_stem = Path(elf).stem if elf else "custom"
                while "." in elf_stem:
                    elf_stem = elf_stem.rsplit(".", 1)[0]
                # Auto-run golden if golden data doesn't exist
                golden_ok = True
                golden_path = GOLDEN_DIR / elf_stem
                if not golden_path.exists() or not (golden_path / "trace.json").exists():
                    await broadcast_log(f"No golden data for {elf_stem} - running golden first...")
                    golden_cmd = [PYTHON, RUN_GOLDEN, elf_stem, "--elf", elf, "--timeout", "30"]
                    bench_name = elf_stem
                    for suffix in ("_riscv64", "_aarch64", "_arm"):
                        bench_name = bench_name.removesuffix(suffix)
                    fim_yaml = FIM_ROOT / "benchmarks" / bench_name / "fim.yaml"
                    if fim_yaml.exists():
                        golden_cmd += ["--config", str(fim_yaml)]
                    rc = await _run_subprocess(golden_cmd, f"golden {elf_stem}")
                    if rc != 0:
                        await broadcast({"type": "error", "message": f"Golden run failed for {elf_stem} (exit {rc})"})
                        golden_ok = False
                if golden_ok:
                    cfg_path = _write_custom_config(payload)
                    await _run_subprocess([PYTHON, RUN_CAMPAIGN, cfg_path], elf_stem)
                    try:
                        os.unlink(cfg_path)
                    except Exception:
                        pass
            elif action == "batch":
                await _run_batch(payload)
            elif action == "golden":
                bench = payload if isinstance(payload, str) else payload.get("benchmark", "")
                cmd = [PYTHON, RUN_GOLDEN, bench]
                await _run_subprocess(cmd, f"golden {bench}")
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001
            # A bad request (e.g. a non-numeric seed rejected by
            # _write_custom_config) must not kill the queue worker task.
            await broadcast({"type": "error", "message": f"request failed: {e}"})
        finally:
            queue.task_done()

async def _run_batch(payload: dict):
    """
    Run multiple ELFs × sections sequentially with the same config.
    Each (elf, section) pair is its own campaign.
    If no sections specified, each ELF is one campaign (original behaviour).
    Broadcasts batch_start, per-campaign batch_benchmark_start, then batch_complete.
    """
    elfs     = payload.get("elfs", [])
    sections = payload.get("sections", [])  # e.g. [".bss", ".data"]

    if not elfs:
        await broadcast({"type": "error", "message": "batch: no ELFs specified"})
        return

    # Build the full list of (elf, section_or_None) jobs
    jobs = []
    for elf in elfs:
        if sections:
            for sec in sections:
                jobs.append((elf, sec))
        else:
            jobs.append((elf, None))

    total = len(jobs)
    await broadcast({"type": "batch_start", "total": total,
                     "benchmarks": [Path(e).stem for e, _ in jobs]})

    for idx, (elf, section) in enumerate(jobs):
        if not os.path.exists(elf):
            await broadcast({"type": "error",
                             "message": f"batch: ELF not found: {elf}"})
            continue

        bench_payload = dict(payload)
        bench_payload["elf"] = elf
        if section:
            bench_payload["memory_section"] = section
            bench_payload.pop("memory_start", None)
            bench_payload.pop("memory_end",   None)

        cfg_path = _write_custom_config(bench_payload)
        elf_stem = Path(elf).stem
        while "." in elf_stem:
            elf_stem = elf_stem.rsplit(".", 1)[0]
        tag = f"{elf_stem}{'_' + section.lstrip('.') if section else ''}"

        await broadcast({"type": "batch_benchmark_start",
                         "index": idx, "total": total,
                         "benchmark": tag, "section": section or ""})

        # Auto-run golden if needed
        golden_path = GOLDEN_DIR / elf_stem
        if not golden_path.exists() or not (golden_path / "trace.json").exists():
            await broadcast_log(f"No golden data for {elf_stem} - running golden first...")
            golden_cmd = [PYTHON, RUN_GOLDEN, elf_stem, "--elf", elf, "--timeout", "30"]
            bench_name = elf_stem
            for suffix in ("_riscv64", "_aarch64", "_arm"):
                bench_name = bench_name.removesuffix(suffix)
            fim_yaml = FIM_ROOT / "benchmarks" / bench_name / "fim.yaml"
            if fim_yaml.exists():
                golden_cmd += ["--config", str(fim_yaml)]
            rc = await _run_subprocess(golden_cmd, f"golden {elf_stem}")
            if rc != 0:
                await broadcast({"type": "error", "message": f"Golden run failed for {elf_stem}"})
                continue

        try:
            await _run_subprocess([PYTHON, RUN_CAMPAIGN, cfg_path], tag)
        finally:
            try:
                os.unlink(cfg_path)
            except Exception:
                pass

    await broadcast({"type": "batch_complete", "total": total})

# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------
async def handle(writer: asyncio.StreamWriter, msg: dict):
    action = msg.get("action")

    if action == "list_configs":
        await send(writer, {"type": "configs", "items": list_configs()})

    elif action == "list_benchmarks":
        await send(writer, {"type": "benchmarks", "items": list_benchmarks()})

    elif action == "build_benchmark":
        bench = msg.get("benchmark", "")
        arch = msg.get("arch", "riscv64")
        if not bench:
            await send(writer, {"type": "error", "message": "build_benchmark: no benchmark name provided"})
            return
        if not _safe_name(bench):
            await send(writer, {"type": "error", "message": f"build_benchmark: bad name {bench!r}"})
            return
        bench_dir = FIM_ROOT / "benchmarks" / bench
        if not bench_dir.exists():
            await send(writer, {"type": "error", "message": f"Benchmark not found: {bench}"})
        else:
            build_script = str(FIM_ROOT / "sdk" / "build.sh")
            cmd = ["bash", build_script, str(bench_dir), "--arch", arch]
            await send(writer, {"type": "build_start", "benchmark": bench, "arch": arch})
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    cwd=str(FIM_ROOT))
                output = []
                async for raw in proc.stdout:
                    line = raw.decode(errors="replace").rstrip()
                    output.append(line)
                    await send(writer, {"type": "build_log", "line": line})
                await proc.wait()
                elf_path = str(bench_dir / "build" / f"{bench}_{arch}.elf")
                # Copy to uploads
                if os.path.isfile(elf_path):
                    import shutil
                    dest = str(UPLOADS_DIR / f"{bench}_{arch}.elf")
                    shutil.copy2(elf_path, dest)
                await send(writer, {"type": "build_done", "benchmark": bench, "arch": arch,
                                    "exit_code": proc.returncode,
                                    "elf": elf_path if proc.returncode == 0 else None})
            except Exception as e:
                await send(writer, {"type": "error", "message": f"Build failed: {e}"})

    elif action == "list_elfs":
        await send(writer, {"type": "elfs", "items": list_elfs()})

    elif action == "list_sections":
        elf_path = msg.get("elf", "")
        await send(writer, {"type": "sections", "elf": elf_path, "items": list_sections(elf_path)})

    elif action == "list_variables":
        elf_path = msg.get("elf", "")
        await send(writer, {"type": "variables", "elf": elf_path, "items": list_variables(elf_path)})

    elif action == "list_results":
        await send(writer, {"type": "results", "items": list_results()})

    elif action == "get_result":
        name   = msg.get("name", "")
        if not _safe_name(name):
            await send(writer, {"type": "error", "message": f"Invalid result name: {name!r}"})
            return
        detail = get_result_detail(name)
        if detail:
            await send(writer, {"type": "result_detail", **detail})
        else:
            await send(writer, {"type": "error", "message": f"Result not found: {name}"}),

    elif action == "status":
        await send(writer, {"type": "status", "state": campaign_state,
                            "campaign": campaign_name, "clients": len(clients)})

    elif action == "start":
        config   = msg.get("config", "")
        if not _safe_name(config):
            await send(writer, {"type": "error", "message": f"Invalid config name: {config!r}"})
            return
        cfg_path = str(CONFIGS_DIR / config)
        if not os.path.exists(cfg_path):
            await send(writer, {"type": "error", "message": f"Config not found: {config}"})
            return
        if campaign_state == "running":
            await send(writer, {"type": "error", "message": "Campaign already running"})
            return
        await queue.put(("campaign", cfg_path))
        await send(writer, {"type": "queued", "config": config})

    elif action == "start_custom":
        elf = msg.get("elf", "")
        if not elf or not os.path.exists(elf):
            await send(writer, {"type": "error", "message": f"ELF not found: {elf}"}),
            return
        if campaign_state == "running":
            await send(writer, {"type": "error", "message": "Campaign already running"})
            return
        await queue.put(("custom", msg))
        await send(writer, {"type": "queued", "elf": elf})

    elif action == "start_batch":
        elfs = msg.get("elfs", [])
        if not elfs:
            await send(writer, {"type": "error", "message": "start_batch: no elfs provided"})
            return
        if campaign_state == "running":
            await send(writer, {"type": "error", "message": "Campaign already running"})
            return
        await queue.put(("batch", msg))
        await send(writer, {"type": "queued", "batch": len(elfs)})

    elif action == "golden":
        if campaign_state == "running":
            await send(writer, {"type": "error", "message": "Campaign already running"})
            return
        await queue.put(("golden", msg.get("benchmark", "")))
        await send(writer, {"type": "queued", "golden": msg.get("benchmark")})

    elif action == "stop":
        global campaign_proc
        if campaign_proc and campaign_proc.returncode is None:
            campaign_proc.terminate()
            await send(writer, {"type": "stopped"})
        elif campaign_state == "running":
            # Parallel path: the work is in the worker fleet, not a local
            # subprocess we can terminate. Be honest rather than silently
            # no-op or falsely claim nothing is running -- fleet cancellation
            # is not wired yet.
            await send(writer, {"type": "error",
                                "message": "stop not supported for a parallel "
                                           "campaign yet"})
        else:
            await send(writer, {"type": "error", "message": "No campaign running"})

    else:
        await send(writer, {"type": "error", "message": f"Unknown action: {action}"}),

# ---------------------------------------------------------------------------
# Connection handler
# ---------------------------------------------------------------------------
async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    addr = writer.get_extra_info("peername")
    clients.add(writer)
    print(f"[+] {addr}  ({len(clients)} connected)")
    try:
        # Welcome
        await send(writer, {
            "type": "welcome", "server": "FIM Campaign Server",
            "version": "2.0", "root": str(FIM_ROOT),
            "time": datetime.now().isoformat(),
        })
        # Current status
        await send(writer, {"type": "status", "state": campaign_state,
                            "campaign": campaign_name, "clients": len(clients)})
        # Replay log buffer so reconnecting clients catch up
        if log_buffer:
            await send(writer, {"type": "log_replay", "lines": list(log_buffer)})

        # Read loop
        while True:
            try:
                raw = await reader.readline()
            except Exception:
                break
            if not raw:
                break
            raw = raw.strip()
            if not raw:
                continue
            try:
                await handle(writer, json.loads(raw))
            except json.JSONDecodeError:
                await send(writer, {"type": "error", "message": "invalid JSON"})
    finally:
        clients.discard(writer)
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass
        print(f"[-] {addr}  ({len(clients)} connected)")

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
async def main():
    print(f"FIM Campaign Server  |  root={FIM_ROOT}  |  port={PORT}")
    asyncio.create_task(queue_worker())
    server = await asyncio.start_server(handler, HOST, PORT)
    print(f"Listening on tcp://{HOST}:{PORT}")
    async with server:
        await server.serve_forever()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nServer stopped.")
