# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Parallel-result consolidation.

The distributed path runs each injection as its own worker job; each job
writes a one-row CSV at <out>/injections/<i>/injections.csv (see
run_campaign.run_single_index). When the last job finishes, exactly one
worker calls consolidate() to merge those per-index rows into one
<out>/injections.csv -- the SAME artifact the single-process run produces,
sorted by injection_id -- and to compute the outcome tally the ledger
compares against single-process.

Why a separate merge instead of N workers appending to one file: concurrent
appends race and interleave rows; per-index files are collision-free (each
worker owns its own path), and the merge is a single-reader pass after the
fleet is done.
"""
import csv
import glob
import json
import logging
import os
import shutil
import time

from fim.analysis.classifier import (CORE_OUTCOME_ORDER, NON_SILICON_OUTCOMES,
                                     outcome_statistics)
from fim.analysis.results_txt import write_results_txt
from typing import Optional, Tuple

logger = logging.getLogger(__name__)


# Columns the human-facing injections.csv always keeps, even when empty for a
# given run, so the core schema is stable across backends and outcome mixes.
# Everything else (the gem5 cache/power/ECC block) is dropped when no row in
# the campaign populates it -- a QEMU register/memory run thus sheds ~24 always
# -empty trailing columns instead of emitting a wall of commas.
_CSV_CORE_COLUMNS = (
    "injection_id", "timestamp", "instruction_count", "target_type",
    "target_name", "original_value", "faulty_value", "bit_position",
    "outcome", "execution_time", "exit_code", "timed_out", "sdc_details",
    "state_match",
)


def _campaign(config):
    """The campaign View of the configuration a caller passed; an absent
    one reads as empty."""
    from fim.campaigns.campaign_view import campaign_spec
    return campaign_spec(config)


def _plan(config):
    from fim.campaigns.fault_plan import fault_plan
    return fault_plan(config or {})


def _text(value):
    """A value as the summary writes it: absent is empty, not None."""
    return "" if value is None else value


def _cell_has_value(v) -> bool:
    return v is not None and str(v) != ""


def prune_empty_columns(fieldnames, rows):
    """Drop columns that are empty in every row, keeping the core schema.

    `fieldnames` is the full ordered header; `rows` is a list of dicts. Returns
    a new ordered fieldnames list: a column survives if it is in the core set OR
    at least one row has a non-empty value for it. Order is preserved.
    """
    kept = []
    for col in fieldnames:
        if col in _CSV_CORE_COLUMNS:
            kept.append(col)
            continue
        # 0 is a value (cache way 0, set 0, exit code 0), not
        # an empty cell. Only None and "" mean "nothing recorded".
        if any(_cell_has_value(r.get(col)) for r in rows):
            kept.append(col)
    return kept


def _unreadable_index_row(path: str) -> dict:
    """A stand-in row when one per-index CSV cannot be parsed.

    The directory name is the 1-based injection id (injections/0149/).
    """
    inj = os.path.basename(os.path.dirname(path))
    try:
        inj_id = str(int(inj))
    except ValueError:
        inj_id = inj
    return {
        "injection_id": inj_id,
        "outcome": "infrastructure_failure",
        "error_message": "injections.csv field exceeds the reader limit",
        "sdc_details": "",
    }


def _out_dir_from_index_csv(index_csv: str) -> str:
    """<out>/injections/<i>/injections.csv -> <out>. The per-index layout is
    fixed by run_single_index, so two dirname() hops off the <i> dir."""
    index_dir = os.path.dirname(os.path.abspath(index_csv))      # .../<i>
    injections_dir = os.path.dirname(index_dir)                   # .../injections
    return os.path.dirname(injections_dir)                        # .../<out>


def consolidate(out_dir: str,
                config: Optional[dict] = None,
                campaign_id: Optional[str] = None,
                expected_count: Optional[int] = None) -> Tuple[str, dict, int]:
    """Merge <out>/injections/*/injections.csv into <out>/injections.csv.

    Returns (consolidated_csv_path, outcome_tally, row_count). Rows are sorted
    by injection_id (int) so the merged file is byte-stable regardless of the
    order workers finished -- the property that makes the parallel tally
    comparable to single-process. Missing/empty per-index files are skipped;
    the caller decides whether a short count is acceptable.

    Also writes report.tsv, metadata.json and results.txt next to
    injections.csv so the parallel result tree carries the SAME summary
    artifacts a single-process run produces (the inline runner writes them
    via _save_tsv_report / _save_metadata / _save_results_txt; the parallel
    path never calls those, so without this the summary download has only
    injections.csv). config/campaign_id, when
    provided, populate metadata fields that aren't in the per-index rows
    (benchmark, seed, fault_model); they default sensibly when absent.
    """
    from fim.analysis.csv_io import raise_injections_field_limit
    raise_injections_field_limit()

    pattern = os.path.join(out_dir, "injections", "*", "injections.csv")
    rows = []
    fieldnames: Optional[list] = None
    for path in glob.glob(pattern):
        try:
            with open(path, newline="") as fh:
                reader = csv.DictReader(fh)
                names = list(reader.fieldnames) if reader.fieldnames else None
                file_rows = list(reader)
        except csv.Error:
            # One cell still over the raised limit. Keep the injection in
            # the merge as a failed read so the closer does not abort the
            # campaign, and so the row is not silently missing.
            rows.append(_unreadable_index_row(path))
            continue
        except OSError:
            continue
        if fieldnames is None and names:
            fieldnames = names
        rows.extend(file_rows)

    def _ikey(r: dict) -> int:
        try:
            return int(r.get("injection_id") or 0)
        except (TypeError, ValueError):
            return 0

    rows.sort(key=_ikey)

    tally: dict = {}
    for r in rows:
        outcome = (r.get("outcome") or "unknown").strip()
        tally[outcome] = tally.get(outcome, 0) + 1

    consolidated = os.path.join(out_dir, "injections.csv")
    if fieldnames is None:
        # No per-index rows found; write a header-only file so downstream
        # readers don't choke on a missing artifact.
        fieldnames = [
            "injection_id", "timestamp", "instruction_count", "target_type",
            "target_name", "original_value", "faulty_value", "bit_position",
            "outcome", "execution_time", "error_message",
        ]
    out_fieldnames = prune_empty_columns(fieldnames, rows)
    with open(consolidated, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=out_fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in out_fieldnames})

    _write_report_tsv(out_dir, rows, tally, config, campaign_id)
    _write_metadata(out_dir, rows, tally, config, campaign_id, expected_count)
    _write_fleet_provenance(out_dir, rows)
    _write_results_summary(out_dir, rows, config, campaign_id, expected_count)
    _snapshot_source(out_dir, config)
    _seal_fleet_provenance(out_dir)

    return consolidated, tally, len(rows)


def _file_hash(entry) -> Optional[str]:
    """The sha256 of a file entry of a provenance manifest (here the
    campaign file's)."""
    return (entry or {}).get("sha256")


def _provenance_identity(manifest: dict) -> dict:
    """The parts of a per-index manifest that must agree across a campaign:
    what was run (ELF, config, golden, included files) and what ran it (core
    version and source tree, resolved simulator). Hostnames and times may
    differ between workers; these may not. The ELF is compared by its
    loaded image: two builds of the same code that differ only
    in debug information or build metadata ran the same program. A
    manifest without the image hash has only the whole-file hash."""
    inputs = manifest.get("inputs") or {}
    tool = manifest.get("toolchain") or {}
    bench = inputs.get("benchmark") or {}
    return {
        "elf_image_sha256": bench.get("elf_image_sha256") or bench.get("elf_sha256"),
        "config_sha256": _file_hash(inputs.get("config")),
        # The Golden's files by content; where each worker found them is
        # its own path.
        "golden": {k: v for k, v in (inputs.get("golden_run") or {}).items()
                   if k != "path"},
        "included_files": [(f.get("path"), f.get("sha256"))
                           for f in inputs.get("included_files") or []],
        "core_version": (tool.get("fim") or {}).get("version"),
        "core_source_sha256": (tool.get("fim") or {}).get("source_tree_sha256"),
        "simulator": tool.get("qemu_resolved"),
        "parameters": manifest.get("parameters"),
    }


def _fleet_environment(manifests: dict) -> dict:
    """The environment of a fleet campaign: the one every index ran in, or,
    when the workers differ, each distinct environment with its indices."""
    distinct: list = []
    for idx in sorted(manifests):
        env = manifests[idx].get("environment") or {}
        for entry in distinct:
            if entry["environment"] == env:
                entry["indices"].append(idx)
                break
        else:
            distinct.append({"environment": env, "indices": [idx]})
    if len(distinct) == 1:
        return distinct[0]["environment"]
    return {"workers": distinct}


def _fleet_execution(manifests: dict, rows: list) -> dict:
    """When the indices ran and how the merged rows divide: the same
    counts a local campaign records, from the merged injections.csv."""
    from fim.analysis.classifier import is_framework_row
    started = [m.get("execution", {}).get("started_at") for m in manifests.values()]
    completed = [m.get("execution", {}).get("completed_at") for m in manifests.values()]
    failed = sum(1 for r in rows if is_framework_row(r.get("outcome")))
    return {
        "started_at": min((t for t in started if t), default=None),
        "completed_at": max((t for t in completed if t), default=None),
        "injections_completed": len(rows) - failed,
        "injections_failed": failed,
    }


def _seal_fleet_provenance(out_dir: str) -> None:
    """Hash the merged outputs into the fleet provenance.json and compute
    its integrity block last, after every field (the source snapshot's
    included) is written, as a local campaign's finalize() does."""
    from fim.utils.provenance import (_compute_content_hash, _compute_record_hash,
                                      _sha256_file)
    prov_path = os.path.join(out_dir, "provenance.json")
    try:
        with open(prov_path) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(manifest, dict) or "fleet" not in manifest:
        return
    outputs = {}
    for label, name in (("injections_csv", "injections.csv"),
                        ("report_tsv", "report.tsv"),
                        ("faultlist_json", "faultlist.json")):
        path = os.path.join(out_dir, name)
        if os.path.isfile(path):
            outputs[label] = {"path": path, "sha256": _sha256_file(path)}
    manifest["outputs"] = outputs
    manifest.pop("integrity", None)
    manifest["integrity"] = {
        "content_hash": _compute_content_hash(manifest),
        "record_hash": _compute_record_hash(manifest),
    }
    try:
        with open(prov_path, "w") as f:
            json.dump(manifest, f, indent=2)
    except OSError:
        pass


def _write_fleet_provenance(out_dir: str, rows: Optional[list] = None) -> None:
    """Merge the per-index provenance.json files into the campaign's.

    Each fleet job fingerprints its own inputs. They should all agree; when
    one does not (a rebuild, a golden retaken or a core deployed while the
    campaign was still running), the campaign is a mix and says so, listing
    the indices that differ from the first."""
    manifests = {}
    for path in glob.glob(os.path.join(out_dir, "injections", "*", "provenance.json")):
        try:
            idx = int(os.path.basename(os.path.dirname(path)))
            with open(path) as fh:
                manifests[idx] = json.load(fh)
        except (OSError, ValueError):
            continue
    if not manifests:
        return
    first = min(manifests)
    ref = _provenance_identity(manifests[first])
    differing = sorted(i for i, m in manifests.items()
                       if _provenance_identity(m) != ref)
    base = manifests[first]
    merged = {
        "schema_version": base.get("schema_version"),
        "campaign_id": base.get("campaign_id"),
        "inputs": base.get("inputs"),
        "toolchain": base.get("toolchain"),
        "parameters": base.get("parameters"),
        "environment": _fleet_environment(manifests),
        "execution": _fleet_execution(manifests, rows or []),
        # The Records the result was made from and, on a Server,
        # the Campaign Machine: the same for every index.
        "artifacts": base.get("artifacts") or {},
        **({"campaign_machine": base["campaign_machine"]}
           if base.get("campaign_machine") else {}),
        "fleet": {
            "indices_with_provenance": len(manifests),
            "reference_index": first,
            "consistent": not differing,
            "differing_indices": differing,
        },
    }
    try:
        with open(os.path.join(out_dir, "provenance.json"), "w") as f:
            json.dump(merged, f, indent=2)
    except OSError:
        pass


def _write_results_summary(out_dir: str, rows: list, config: Optional[dict],
                           campaign_id: Optional[str],
                           expected_count: Optional[int]) -> None:
    """results.txt for a fleet campaign. The simulator it names comes from the
    provenance.json _write_fleet_provenance just merged. Best effort: a
    summary that cannot be written must not fail a campaign whose rows are
    already merged."""
    try:
        ran = None
        elf_path = None
        try:
            with open(os.path.join(out_dir, "provenance.json")) as fh:
                manifest = json.load(fh)
            ran = (manifest.get("toolchain") or {}).get("qemu_resolved")
            inputs = manifest.get("inputs") or {}
            bench = inputs.get("benchmark") or {}
            elf_path = bench.get("elf_path")
        except (OSError, ValueError, AttributeError):
            pass
        expected_ids = _expected_ids(config or {}, expected_count)
        write_results_txt(
            out_dir, campaign_id or os.path.basename(os.path.normpath(out_dir)), config, rows,
            outcome_statistics((r.get("outcome") or "unknown").strip() for r in rows),
            ran, len(expected_ids) if expected_ids is not None else None,
            elf_path=elf_path)
    except Exception:  # noqa: BLE001
        logger.warning("results.txt not written for %s", out_dir, exc_info=True)


def _snapshot_source(out_dir: str, config: Optional[dict]) -> None:
    """Capture the benchmark source + the injected ELF into <out>/source/, so
    the parallel result tree is self-contained for reproduction -- the same
    thing the inline runner's bash _snapshot_source does on the --follow path.

    The parallel/fire-and-forget path never blocks in an ssh session, so that bash
    snapshot never runs for it; this is the gateway-side equivalent, executed
    once by the worker that closes the count (the single consolidate() call).

    The ELF path comes from config['elf_path'] (an absolute path the submitter
    bakes into the campaign config). The benchmark source dir is its grandparent
    (<bench_dir>/build/<elf>). Best-effort: a missing ELF or already-present
    source/ dir is left alone rather than failing the campaign's terminal stamp.
    """
    if not config:
        return
    source_dir = os.path.join(out_dir, "source")
    if os.path.isdir(source_dir):
        # The inline path already snapshotted this tree; don't clobber it.
        return
    elf_path = _campaign(config).elf_path
    if not elf_path or not os.path.isfile(elf_path):
        return
    bench_dir = os.path.dirname(os.path.dirname(os.path.abspath(elf_path)))
    os.makedirs(source_dir, exist_ok=True)

    src_exts = (".c", ".h", ".rs", ".S", ".py")
    src_names = ("Cargo.toml", "fim.yaml", "Makefile")
    try:
        for name in os.listdir(bench_dir):
            full = os.path.join(bench_dir, name)
            if not os.path.isfile(full):
                continue
            if name.endswith(src_exts) or name in src_names:
                shutil.copyfile(full, os.path.join(source_dir, name))
    except OSError:
        pass

    build_dir = os.path.join(source_dir, "build")
    os.makedirs(build_dir, exist_ok=True)
    try:
        shutil.copyfile(
            elf_path, os.path.join(build_dir, os.path.basename(elf_path)))
    except OSError:
        pass

    # provenance.json mirrors the inline bash _snapshot_source so the summary
    # download finds it on the parallel path too. Written only if absent.
    prov_path = os.path.join(out_dir, "provenance.json")
    bench_name = os.path.basename(bench_dir)
    provenance = {}
    if os.path.exists(prov_path):
        # The merged fleet provenance may already be there; add the snapshot
        # fields to it rather than leaving them out.
        try:
            with open(prov_path) as f:
                provenance = json.load(f) or {}
        except (OSError, ValueError):
            provenance = {}
    for key, value in (
        ("snapshot_time", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
        ("benchmark", bench_name),
        ("elf", os.path.basename(elf_path)),
        ("restore_hint", f"cp source/* benchmarks/{bench_name}/"),
    ):
        provenance.setdefault(key, value)
    try:
        with open(prov_path, "w") as f:
            json.dump(provenance, f, indent=2)
    except OSError:
        pass


# Outcome ordering shared by the TSV footer and metadata stats so both files
# agree on which outcomes exist and in what order.
_OUTCOME_ORDER = list(CORE_OUTCOME_ORDER)


def _write_report_tsv(out_dir: str, rows: list, tally: dict,
                      config: Optional[dict],
                      campaign_id: Optional[str]) -> str:
    """Greppable one-line-per-injection TSV, mirroring run_campaign's
    _save_tsv_report column order so a parallel report.tsv is interchangeable
    with a single-process one. Values come straight from the merged CSV rows
    (original_value/faulty_value are already hex strings there), so this does
    no re-formatting beyond the state_match True/False/'' normalization the
    inline writer applies."""
    cfg = _campaign(config)
    tsv_path = os.path.join(out_dir, "report.tsv")
    header = [
        "index", "target_type", "target_name", "instruction_count",
        "bit_position", "original_value", "faulty_value", "outcome",
        "exit_code", "execution_time", "timed_out", "state_match",
        "error_message",
    ]
    # Same rule as the inline writer: hart columns, appended, multicore only.
    multicore = cfg.num_cores > 1
    if multicore:
        header += ["target_core", "target_cluster", "target_pc"]
    with open(tsv_path, "w") as f:
        f.write("\t".join(header) + "\n")
        for r in rows:
            sm = (r.get("state_match") or "").strip()
            if sm in ("True", "true", "1"):
                sm = "True"
            elif sm in ("False", "false", "0"):
                sm = "False"
            else:
                sm = ""
            timed_out = (r.get("timed_out") or "").strip().lower()
            fields = [
                str(r.get("injection_id", "")),
                r.get("target_type", ""),
                r.get("target_name", ""),
                str(r.get("instruction_count", "")),
                str(r.get("bit_position", "")),
                r.get("original_value", ""),
                r.get("faulty_value", ""),
                (r.get("outcome") or "unknown").strip(),
                str(r.get("exit_code", "") or ""),
                str(r.get("execution_time", "")),
                timed_out,
                sm,
                (r.get("error_message") or "").replace("\t", " ").replace("\n", " "),
            ]
            if multicore:
                fields += ["" if r.get(k) is None else str(r.get(k)) for k in
                           ("target_core", "target_cluster", "target_pc")]
            f.write("\t".join(fields) + "\n")

        total = len(rows)
        f.write("\n")
        f.write("# CAMPAIGN SUMMARY\n")
        f.write("# " + "=" * 78 + "\n")
        f.write(f"# Campaign ID:\t{campaign_id or ''}\n")
        f.write(f"# Benchmark:\t{_text(cfg.benchmark)}\n")
        f.write(f"# Seed:\t{_text(cfg.seed)}\n")
        f.write(f"# Fault Model:\t{_text(cfg.fault_model)}\n")
        f.write(f"# Total Injections:\t{total}\n")
        # Same denominators as metadata.json and the inline report: silicon
        # outcomes over valid rows, framework rows over everything.
        invalid = sum(tally.get(o, 0) for o in NON_SILICON_OUTCOMES)
        valid_total = total - invalid
        f.write(f"# Valid Injections:\t{valid_total}\n")
        f.write("#\n")
        f.write("# Outcome Distribution:\n")
        for name in _OUTCOME_ORDER:
            count = tally.get(name, 0)
            if count > 0:
                base = total if name in NON_SILICON_OUTCOMES else valid_total
                pct = (count / base * 100.0) if base else 0.0
                f.write(f"#   {name.upper():12s}:\t{count:5d}\t({pct:5.1f}%)\n")
        f.write("# " + "=" * 78 + "\n")
    return tsv_path


def _target_block_from_rows(rows: list, cfg: dict) -> Optional[dict]:
    """Describe the injected memory span for the fleet path's metadata.json.

    Mode/name/access_size come from config. The address span is harder: the
    consolidating worker never sees the campaign's RESOLVED range (it is computed
    inside each per-injection subprocess and not propagated back), so the only
    span signal here is the addresses in the rows -- a SAMPLE, not the extent.

    For .stack-live that sample IS the answer: there is no static span (the live
    window is [live SP, __stack_top] per injection), so the observed min/max of
    what landed is exactly what we want -> span_source='observed'.

    For variable/section/range, the observed min/max UNDER-reports whenever the
    PRNG didn't draw the extremes (a 4-byte variable hit once reads as 0 bytes).
    Rather than stamp a wrong number, we record mode/name/access_size with a null
    span and span_source='unresolved-in-fleet' so a reader knows the fleet path
    couldn't see the resolved extent. The run_campaign (sequential) path, which
    holds the campaign object, fills the real span for those modes.

    Returns None for register/non-memory campaigns (no memory rows -> no span)."""
    addrs = []
    for r in rows:
        if r.get("target_type") != "memory":
            continue
        name = r.get("target_name")
        if not name:
            continue
        try:
            addrs.append(int(str(name), 0))
        except (TypeError, ValueError):
            continue
    if not addrs:
        return None

    plan = _plan(cfg)
    section = plan.section
    if plan.target_variable:
        mode, name = "variable", plan.target_variable
    elif section:
        mode, name = "section", section
    else:
        mode, name = "range", None

    block = {
        "mode": mode,
        "name": name,
        "access_size": plan.memory_access_size,
    }

    if section in (".stack-live", "stack-live"):
        lo, hi = min(addrs), max(addrs)
        block.update({
            "span_source": "observed",
            "start": f"0x{lo:x}",
            "end": f"0x{hi:x}",
            "bytes": hi - lo,
        })
    else:
        block.update({
            "span_source": "unresolved-in-fleet",
            "start": None,
            "end": None,
            "bytes": None,
        })
    return block


def _expected_ids(cfg: dict, expected_count: Optional[int] = None) -> Optional[list]:
    """The injection_ids the campaign planned, or None when unknown.

    A faultlist replay plans the CSV's own injection_ids (which need not be
    1..N, e.g. a SOFIA subset); a fan-out capped with -n runs only the first
    expected_count of them in injection_id order, the order the faultlist is
    built in. Otherwise the ids are 1..N."""
    if isinstance(expected_count, bool) or not isinstance(expected_count, int) \
            or expected_count <= 0:
        expected_count = None
    plan = _plan(cfg)
    fl = plan.faultlist_csv
    if fl:
        try:
            with open(fl, newline="") as fh:
                ids = sorted(int(r["injection_id"]) for r in csv.DictReader(fh))
        except (OSError, csv.Error, KeyError, TypeError, ValueError):
            ids = None
        if ids:
            return ids[:expected_count] if expected_count else ids
        return list(range(1, expected_count + 1)) if expected_count else None
    n = expected_count or plan.num_injections
    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        return None
    return list(range(1, n + 1))


def _write_metadata(out_dir: str, rows: list, tally: dict,
                    config: Optional[dict],
                    campaign_id: Optional[str],
                    expected_count: Optional[int] = None) -> str:
    """metadata.json carrying campaign identity + the outcome tally as
    statistics. The per-index rows don't know seed/fault_model, so those come
    from config when the caller passes it; the tally is authoritative for the
    outcome counts (it's what the ledger compares)."""
    spec = _campaign(config)
    cfg = config or {}
    total = len(rows)
    # Same denominators as OutcomeClassifier.get_statistics: silicon rates
    # over the valid rows, framework rows as a share of everything.
    invalid = sum(tally.get(o, 0) for o in NON_SILICON_OUTCOMES)
    valid_total = total - invalid
    statistics = {"total": total, "valid_total": valid_total}
    for name in _OUTCOME_ORDER:
        count = tally.get(name, 0)
        base = total if name in NON_SILICON_OUTCOMES else valid_total
        statistics[name] = {
            "count": count,
            "percentage": (count / base * 100.0) if base else 0.0,
        }

    metadata = {
        "campaign_id": campaign_id or "",
        "benchmark": _text(spec.benchmark),
        "seed": _text(spec.seed),
        "num_injections": total if spec.num_injections is None else spec.num_injections,
        "fault_model": _text(spec.fault_model),
        "target_types": spec.target_types if spec.target_types is not None else [],
        "statistics": statistics,
        "completed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    # A fleet index that died before writing its CSV simply has no file, so
    # a short merge looks exactly like a finished one. Say so in the
    # artifact instead of leaving it to whoever reads the counts.
    expected_ids = _expected_ids(cfg, expected_count)
    if expected_ids is not None:
        seen = set()
        for r in rows:
            try:
                seen.add(int(r.get("injection_id") or 0))
            except (TypeError, ValueError):
                pass
        missing = [i for i in expected_ids if i not in seen]
        metadata["expected_injections"] = len(expected_ids)
        metadata["partial"] = bool(missing)
        if missing:
            metadata["missing_indices"] = missing

    target = _target_block_from_rows(rows, cfg)
    if target is not None:
        metadata["target"] = target

    meta_path = os.path.join(out_dir, "metadata.json")
    with open(meta_path, "w") as f:
        json.dump(metadata, f, indent=2)
    return meta_path


def consolidate_from_index_csv(
        index_csv: str,
        config: Optional[dict] = None,
        campaign_id: Optional[str] = None,
        expected_count: Optional[int] = None) -> Tuple[str, dict, int]:
    """Convenience: derive <out> from a per-index CSV path, then consolidate.

    The worker only knows the per-index CSV it just wrote (scraped from the
    runner's 'Results:' line), so this saves it from reconstructing <out>.
    config/campaign_id are forwarded to consolidate() so the summary artifacts
    carry benchmark/seed/fault_model identity."""
    return consolidate(
        _out_dir_from_index_csv(index_csv),
        config=config,
        campaign_id=campaign_id,
        expected_count=expected_count,
    )
