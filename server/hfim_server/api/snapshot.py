# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Freeze a campaign's live inputs at submit time.

Shared by both front doors (the FastAPI gateway and the TCP server),
so it carries no web-framework dependency.
"""
import logging
import os
from typing import Optional

log = logging.getLogger("hfim_server.api.snapshot")


def resolve_input_path(path: str) -> str:
    """Resolve a config path the way the runner will: relative paths are
    relative to the runner's cwd (FIM_ROOT, else our cwd)."""
    if os.path.isabs(path):
        return path
    return os.path.join(os.environ.get("FIM_ROOT", os.getcwd()), path)


def faultlist_rowcount(path: str) -> Optional[int]:
    """Data rows (header excluded, blank lines ignored) in a faultlist CSV,
    or None if it cannot be read. A replay CSV is often a prior
    injections.csv, whose SDC detail cells may exceed the default csv
    field limit, so the limit is raised before reading."""
    import csv as _csv  # noqa: PLC0415

    from hfim_server.csv_fields import raise_injections_field_limit

    raise_injections_field_limit()
    try:
        with open(path, newline="") as fh:
            rows = [r for r in _csv.reader(fh) if any(c.strip() for c in r)]
    except OSError:
        return None
    return max(0, len(rows) - 1)


# Directories never copied when snapshotting a benchmark: build output (the
# injected ELF is copied on its own), VCS/venv/cache trees, and result trees.
_SNAPSHOT_IGNORE = ("build", ".git", "__pycache__", ".venv", "venv",
                    "node_modules", "target", "results", "golden")


def snapshot_inputs(config_path: str, campaign_dir: str) -> str:
    """Freeze a campaign's live inputs at submit time and return the path of
    the gateway-owned config that points at the frozen copies.

    The submitter hands us a config whose elf_path, golden_dir and faultlist_csv
    point into the student's live workspace. A second submit of the same
    benchmark rebuilds that ELF and may rm -rf + regenerate that golden while
    this campaign's jobs are still queued, so later injections would silently
    run a different binary against a different reference. We copy all three
    under <campaign_dir>/inputs/ and rewrite the keys core honours for them
    (elf_path, benchmark_elf for gem5, golden_dir, faultlist_csv).

    The ELF is copied into <inputs>/<bench>/build/ together with the rest of
    the benchmark dir (sources, fim.yaml, feeder scripts), because core
    derives benchmark_dir (feeder commands, lifecycle hooks, the consolidated
    source/ snapshot) from the ELF's grandparent. Each input is best-effort:
    if one cannot be copied the key keeps its live path (the run then reads
    the live file), and the reason is logged."""
    import shutil  # noqa: PLC0415

    import yaml  # noqa: PLC0415

    owned_config = os.path.join(campaign_dir, "campaign.yaml")
    inputs = os.path.join(campaign_dir, "inputs")
    try:
        with open(config_path) as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:  # noqa: BLE001
        cfg = None
    if not isinstance(cfg, dict):
        shutil.copyfile(config_path, owned_config)
        return owned_config
    changed = False

    elf = cfg.get("elf_path")
    if elf and os.path.isfile(resolve_input_path(str(elf))):
        src = os.path.abspath(resolve_input_path(str(elf)))
        parent = os.path.dirname(src)
        try:
            if os.path.basename(parent) == "build":
                bench_dir = os.path.dirname(parent)
                snap_bench = os.path.join(inputs, os.path.basename(bench_dir))
                shutil.copytree(
                    bench_dir, snap_bench, symlinks=True,
                    ignore=shutil.ignore_patterns(*_SNAPSHOT_IGNORE),
                    dirs_exist_ok=True)
                dst = os.path.join(snap_bench, "build", os.path.basename(src))
            else:
                dst = os.path.join(inputs, "elf", os.path.basename(src))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            if cfg.get("benchmark_elf") in (elf, src):
                cfg["benchmark_elf"] = dst
            cfg["elf_path"] = dst
            changed = True
        except OSError as e:
            log.warning("could not snapshot ELF %s (%s); campaign uses the "
                        "live file", src, e)

    golden = cfg.get("golden_dir")
    if golden and os.path.isdir(resolve_input_path(str(golden))):
        src = os.path.abspath(resolve_input_path(str(golden)))
        # Keep the basename: core derives the checkpoint base from it.
        dst = os.path.join(inputs, "golden", os.path.basename(src.rstrip("/")))
        try:
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            cfg["golden_dir"] = dst
            changed = True
        except (OSError, shutil.Error) as e:
            log.warning("could not snapshot golden %s (%s); campaign uses the "
                        "live dir", src, e)

    fl = cfg.get("faultlist_csv")
    if fl and os.path.isfile(resolve_input_path(str(fl))):
        src = os.path.abspath(resolve_input_path(str(fl)))
        dst = os.path.join(inputs, "faultlist", os.path.basename(src))
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            cfg["faultlist_csv"] = dst
            changed = True
        except OSError as e:
            log.warning("could not snapshot faultlist %s (%s)", src, e)

    if changed:
        with open(owned_config, "w") as fh:
            yaml.safe_dump(cfg, fh, sort_keys=False)
    else:
        shutil.copyfile(config_path, owned_config)
    return owned_config


# ---- cleanup ----------------------------------------------------------------
#
# snapshot_inputs copies the benchmark, its ELF and the whole golden dir
# (which can hold a large snapshot.qcow2) for every campaign, and those copies
# are only needed while the campaign's injections can still run. Whoever
# stamps the terminal status removes <campaign>/inputs right after, and a
# retention sweep on the gateway removes whole campaign dirs left behind by a
# crash or by a path that never reaches that point (an enqueue that failed
# partway). campaign.yaml stays until the sweep: it is small, and a job
# redelivered after the finish still loads it instead of failing on a missing
# config.
#
# The golden copy is a real copy, not a hardlink. core never writes the
# frozen golden during a campaign (it opens snapshot.qcow2 with -snapshot or
# copies it to a work file), but the LIVE golden it would be linked to is
# rewritten in place: run_golden.py recreates snapshot.qcow2 with qemu-img
# create and savevm, and rewrites trace.json, on the same inode unless the
# caller rm -rf'd the dir first. A hardlink would let the next golden change
# the reference of a campaign still in flight, which is what the snapshot
# exists to prevent.

TERMINAL_STATUSES = ("done", "failed", "cancelled")
DEFAULT_RETENTION_DAYS = 7


def campaigns_root() -> str:
    from hfim_server.worker.agent import default_work_root  # noqa: PLC0415

    return os.path.join(default_work_root(), "campaigns")


def _campaign_path(cid: str) -> Optional[str]:
    # A campaign id is one path component; anything else is not ours to
    # delete.
    if not cid or os.path.basename(cid) != cid or cid in (".", ".."):
        return None
    return os.path.join(campaigns_root(), cid)


def remove_campaign_inputs(cid: str) -> bool:
    """Delete <work_root>/campaigns/<cid>/inputs. Returns True if something
    was removed. Never raises: a cleanup failure must not turn a finished
    campaign into a failed one."""
    import shutil  # noqa: PLC0415

    base = _campaign_path(cid)
    if base is None:
        return False
    inputs = os.path.join(base, "inputs")
    if not os.path.isdir(inputs):
        return False
    shutil.rmtree(inputs, ignore_errors=True)
    removed = not os.path.exists(inputs)
    if removed:
        log.info("removed frozen inputs of finished campaign %s", cid)
    else:
        log.warning("could not fully remove %s", inputs)
    return removed


def retention_days() -> float:
    """FIM_SNAPSHOT_RETENTION_DAYS, default 7. Zero or negative turns the
    sweep off."""
    raw = os.environ.get("FIM_SNAPSHOT_RETENTION_DAYS", "").strip()
    try:
        return float(raw) if raw else float(DEFAULT_RETENTION_DAYS)
    except ValueError:
        return float(DEFAULT_RETENTION_DAYS)


def sweep_campaign_dirs(ledger, days: Optional[float] = None,
                        now: Optional[float] = None) -> list:
    """Remove campaign dirs older than `days` whose ledger status is
    terminal. Returns the removed campaign ids.

    Age is the dir's mtime: set when the gateway creates it at submit and
    bumped when the finish removes inputs/, so a dir is swept `days` after
    the later of the two. A dir whose campaign has no ledger row, or a non-terminal one,
    is kept: without a terminal status nothing proves its jobs are over.
    With the ledger disabled nothing can be proven, so nothing is swept."""
    import shutil  # noqa: PLC0415
    import time  # noqa: PLC0415

    days = retention_days() if days is None else days
    if days <= 0 or ledger is None or not getattr(ledger, "enabled", False):
        return []
    root = campaigns_root()
    try:
        names = os.listdir(root)
    except OSError:
        return []
    cutoff = (time.time() if now is None else now) - days * 86400
    removed = []
    for cid in sorted(names):
        path = _campaign_path(cid)
        if path is None or not os.path.isdir(path):
            continue
        try:
            if os.stat(path).st_mtime > cutoff:
                continue
        except OSError:
            continue
        try:
            status = (ledger.campaign_progress(cid) or {}).get("status")
        except Exception:  # noqa: BLE001
            log.exception("ledger lookup failed for %s; keeping it", cid)
            continue
        if status not in TERMINAL_STATUSES:
            continue
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            removed.append(cid)
    if removed:
        log.info("retention sweep removed %d campaign dir(s) older than %g "
                 "day(s)", len(removed), days)
    return removed
