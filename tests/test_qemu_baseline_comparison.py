# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline QEMU baseline comparison regressions. All candidate campaign evidence here is synthetic."""

import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timezone

import pytest

from fim.core.artifacts.hashing import hex_file, hex_tree
from tests.test_backend_parity import _RELEASE_CAMPAIGN_KEYS, _RELEASE_ELF_SHA256, _check_release_run
from tests.tools.compare_qemu_baseline import BASELINES, REPO, ParityMismatch, main
from tests.tools.qemu_control_inputs import _INSTALLED, _RELEASE, control_inputs, verify_inputs


def write_csv(directory, rows):
    with (directory / "injections.csv").open("w", newline="") as stream:
        csv.writer(stream).writerows(rows)


def candidate_rows(bit_width):
    with BASELINES[bit_width].open(newline="") as stream:
        header, *rows = csv.reader(stream)
    times = header.index("outcome") + 1
    header[times:times] = ["execution_time", "error_message"]
    header.insert(1, "timestamp")
    for row in rows:
        row[times:times] = ["1.23", "synthetic,\nmessage"]
        row.insert(1, "synthetic time")
    return [header, *rows]


@pytest.mark.parametrize(("case", "code", "message"), [
    ("match", 0, "5 injections"),
    ("value", 1, "row 2, outcome"),
    ("header", 1, "stable header differs"),
    ("order", 1, "row 1, injection_id"),
    ("count", 1, "expected 5 injections, got 4"),
    ("width", 2, "fields"),
    ("duplicate", 2, "duplicate column"),
    ("empty", 2, "missing header"),
    ("header_only", 2, "no injection rows"),
    ("missing", 2, "injections.csv"),
])
def test_csv_comparator(tmp_path, case, code, message, capsys):
    rows = candidate_rows(64)
    if case == "value":
        rows[2][rows[0].index("outcome")] = "sdc"
    elif case == "header":
        rows[0][0] = "different"
    elif case == "order":
        rows[1], rows[2] = rows[2], rows[1]
    elif case == "count":
        rows.pop()
    elif case == "width":
        rows[1].append("extra")
    elif case == "duplicate":
        rows[0][-1] = rows[0][0]
    elif case == "empty":
        rows.clear()
    elif case == "header_only":
        del rows[1:]
    if case != "missing":
        write_csv(tmp_path, rows)
    assert main(["compare_qemu_baseline", str(tmp_path)]) == code
    output = capsys.readouterr()
    assert message in output.out + output.err


def artifacts_for(records):
    return {
        "records": {k: v.to_dict() for k, v in records.items()},
        **{k + "_key": v.key for k, v in records.items()},
    }


def parameters_for(width, *, current):
    params = {
        "seed": 42, "num_injections": 5, "injection_mode": "icount", "bit_width": width,
        "fault_model": "single_bit_flip", "target_types": ["register"], "timeout": 120,
        "target_registers": [f"{bank}{i}" for bank, count in (("a", 8), ("s", 12), ("t", 7))
                             for i in range(count)],
    }
    if current:
        params["sampling_with_replacement"] = True
    return params


@pytest.mark.parametrize("width", (32, 64))
@pytest.mark.parametrize("version,descriptor", (("3", _RELEASE), ("5", _INSTALLED),
                                                ("6", _INSTALLED)))
def test_native_control_identity(width, version, descriptor):
    records = control_inputs(width, measurement=version, descriptor=descriptor)
    if version == "3":
        assert records["campaign"].key == _RELEASE_CAMPAIGN_KEYS[width]
    params = parameters_for(width, current=version != "3")
    verify_inputs(artifacts_for(records), width, _RELEASE_CAMPAIGN_KEYS[width], params)


@pytest.mark.parametrize("version,descriptor", (("3", _INSTALLED), ("5", _RELEASE),
                                                ("6", _RELEASE), ("7", _INSTALLED)))
def test_unobserved_descriptor_pair_is_not_a_reference(version, descriptor):
    with pytest.raises(ParityMismatch):
        control_inputs(64, measurement=version, descriptor=descriptor)


@pytest.mark.parametrize("change", (
    "seed", "replacement", "simulator", "contract", "version", "key", "digest", "parent",
    "checkpoint", "width", "missing", "extra", "extra_kind", "duplicate", "kind", "release",
))
def test_reject_altered_current_record(change):
    from fim.core.artifacts.records import InputFingerprint, InputRecord

    raw = artifacts_for(control_inputs(64, measurement="5", descriptor=_INSTALLED))
    expected = _RELEASE_CAMPAIGN_KEYS[64]
    rows = raw["records"]
    plan = rows["campaign"]
    if change in ("seed", "replacement", "checkpoint", "extra"):
        # Reseal the altered record. Internal consistency is insufficient.
        category, name, value = {
            "seed": ("injection_plan", "seed", "100"),
            "replacement": ("injection_plan", "sampling_with_replacement", "false"),
            "checkpoint": ("checkpoint_key", "record_key", "a" * 16),
            "extra": ("injection_plan", "unknown", "true"),
        }[change]
        plan["fingerprints"] = [
            f for f in plan["fingerprints"] if (f["category"], f["name"]) != (category, name)
        ] + [InputFingerprint(category, name, value).to_dict()]
        altered = InputRecord.from_dict(plan)
        raw["campaign_key"] = altered.key
        rows["campaign"] = altered.to_dict()
    elif change in ("version", "simulator"):
        field = "measurement" if change == "version" else "simulator"
        selected, = (r for r in rows["golden"]["fingerprints"] if r["category"] == field)
        selected["value"] = "6" if change == "version" else "native:sha256:" + "0" * 64
    elif change == "contract":
        rows["golden"]["fingerprints"].append(InputFingerprint("contract", "fim.yaml", "absent").to_dict())
    elif change == "width":
        raw = artifacts_for(control_inputs(32, measurement="5", descriptor=_INSTALLED))
    elif change == "digest":
        rows["golden"]["record_key_full"] += "0"
    elif change == "key":
        raw["campaign_key"] = expected
    elif change == "parent":
        rows["checkpoint"]["parent_key"] = raw["build_key"]
    elif change == "missing":
        del rows["build"]
    elif change == "extra_kind":
        rows["envelope"] = dict(rows["build"], artifact_kind="envelope")
    elif change == "kind":
        rows["golden"]["artifact_kind"] = "build"
    elif change == "duplicate":
        plan["fingerprints"].append(plan["fingerprints"][0])
    elif change == "release":
        expected = "wrong"
    with pytest.raises(ParityMismatch):
        verify_inputs(raw, 64, expected, parameters_for(64, current=True))


def write_evidence(tmp_path, bit_width, case, *, current=False):
    rows = candidate_rows(bit_width)
    if case == "mismatch":
        rows[1][rows[0].index("outcome")] = "sdc"
    write_csv(tmp_path, rows)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "campaign_id": "synthetic-test-run",
        "toolchain": {"fim": {"source_tree_sha256": hex_tree(REPO / "fim")},
                      "qemu_resolved": {"qemu_path": "qemu-system-riscv64",
                                        "machine": "virt", "cpu": "rv64",
                                        "simulator": "hfim-sim-qemu@9.2.4", "form": "native"}},
        "inputs": {"benchmark": {"elf_path": "mmult_riscv64.elf", "elf_sha256": _RELEASE_ELF_SHA256}},
        "artifacts": artifacts_for(control_inputs(bit_width)),
        "parameters": parameters_for(bit_width, current=current),
        "outputs": {"injections_csv": {"sha256": hex_file(tmp_path / "injections.csv")}},
        "execution": {"started_at": now},
    }
    if current:
        manifest["artifacts"] = artifacts_for(
            control_inputs(bit_width, measurement="5", descriptor=_INSTALLED))
    if case in {"fleet", "swapped_rollup"}:
        for number, row in enumerate(rows[1:], 1):
            index = tmp_path / "injections" / f"{number:04d}"
            index.mkdir(parents=True)
            write_csv(index, [rows[0], row])
            manifest["outputs"]["injections_csv"]["sha256"] = hex_file(index / "injections.csv")
            (index / "provenance.json").write_text(json.dumps(manifest))
        del manifest["outputs"], manifest["execution"]
        manifest["fleet"] = {"consistent": True, "indices_with_provenance": 5,
                             "reference_index": 1, "differing_indices": []}
        if case == "swapped_rollup":
            rows[1][rows[0].index("timestamp")] = "another campaign"
            write_csv(tmp_path, rows)
    elif case == "stale":
        manifest["execution"]["started_at"] = "2000-01-01T00:00:00Z"
    elif case == "wrong_core":
        manifest["toolchain"]["fim"]["source_tree_sha256"] = "different"
    elif case == "wrong_width":
        manifest["parameters"]["bit_width"] = 32
    elif case == "wrong_key":
        manifest["artifacts"]["campaign_key"] = "another setup"
    elif case == "wrong_elf":
        manifest["inputs"]["benchmark"]["elf_sha256"] = "another ELF"
    elif case == "tampered":
        manifest["outputs"]["injections_csv"]["sha256"] = "wrong"
    if case != "no_manifest":
        (tmp_path / "provenance.json").write_text(json.dumps(manifest))


@pytest.mark.parametrize("case", ("single", "fleet"))
@pytest.mark.parametrize("width", (32, 64))
@pytest.mark.parametrize("change", ("valid", "omitted", False, 1, None, "true", "cpu", "machine"))
def test_current_parameters_have_to_match_the_pinned_inputs(tmp_path, width, case, change):
    write_evidence(tmp_path, width, case, current=True)
    if change == "valid":
        _check_release_run(tmp_path, width)
        return
    # Keep every worker consistent with the roll-up. That alone cannot
    # prove that the declared parameters agree with the input records.
    for path in tmp_path.rglob("provenance.json"):
        manifest = json.loads(path.read_text())
        if change in ("cpu", "machine"):
            manifest["toolchain"]["qemu_resolved"][change] = "different"
        elif change == "omitted":
            del manifest["parameters"]["sampling_with_replacement"]
        else:
            manifest["parameters"]["sampling_with_replacement"] = change
        path.write_text(json.dumps(manifest))
    with pytest.raises((ParityMismatch, AssertionError), match="sampling_with_replacement|machine or CPU"):
        _check_release_run(tmp_path, width)


@pytest.mark.parametrize("case", ("single", "fleet"))
def test_original_default_may_be_implicit_but_never_false(tmp_path, case):
    write_evidence(tmp_path, 64, case)
    for path in tmp_path.rglob("provenance.json"):
        manifest = json.loads(path.read_text())
        manifest["parameters"]["sampling_with_replacement"] = False
        path.write_text(json.dumps(manifest))
    with pytest.raises(ParityMismatch, match="sampling_with_replacement"):
        _check_release_run(tmp_path, 64)


@pytest.mark.parametrize("case", ("single", "fleet"))
@pytest.mark.parametrize("current", (False, True))
@pytest.mark.parametrize("key,wrong", (
    ("fault_model", "stuck_at_0"), ("target_types", ["memory"]), ("target_registers", ["a0"]),
    ("timeout", 999), ("seed", 42.0), ("num_injections", 5.0), ("bit_width", 32.0),
    ("injection_mode", "breakpoint"), ("fault_target", "memory"), ("timeout_factor", 3.0),
    ("memory_access_size", True), ("min_instructions", 1), ("timer_scale_factor", 0.1),
    ("unknown_setting", "changed"),
))
def test_parameters_are_bound_to_plan(tmp_path, case, current, key, wrong):
    write_evidence(tmp_path, 32, case, current=current)
    paths = list(tmp_path.rglob("provenance.json"))
    for path in paths:
        manifest = json.loads(path.read_text())
        manifest["parameters"][key] = wrong
        path.write_text(json.dumps(manifest))
    with pytest.raises(ParityMismatch, match="wrong " + key):
        _check_release_run(tmp_path, 32)
    if key in parameters_for(32, current=current):
        for path in paths:
            manifest = json.loads(path.read_text())
            del manifest["parameters"][key]
            path.write_text(json.dumps(manifest))
        with pytest.raises(ParityMismatch, match="wrong " + key):
            _check_release_run(tmp_path, 32)


@pytest.mark.parametrize("column", ("timestamp", "execution_time", "error_message"))
def test_rollup_must_retain_producer_fields(tmp_path, column):
    write_evidence(tmp_path, 64, "fleet", current=True)
    rows = candidate_rows(64)
    offset = rows[0].index(column)
    for row in rows:
        del row[offset]
    write_csv(tmp_path, rows)
    with pytest.raises(AssertionError, match="timing columns|incomplete campaign roll-up"):
        _check_release_run(tmp_path, 64)


@pytest.mark.parametrize("value", ("", "0", "1;3", "duplicate", "short", "long"))
def test_only_empty_optional_worker_columns_can_disappear(tmp_path, value):
    write_evidence(tmp_path, 64, "fleet", current=True)
    folder = tmp_path / "injections" / "0004"
    path = folder / "provenance.json"
    worker = json.loads(path.read_text())
    with (folder / "injections.csv").open(newline="") as stream:
        header, row = csv.reader(stream)
    header.append("timestamp" if value == "duplicate" else "bit_positions")
    if value != "short":
        row.append(value)
    if value == "long":
        row.append("extra")
    write_csv(folder, [header, row])
    worker["outputs"]["injections_csv"]["sha256"] = hex_file(folder / "injections.csv")
    path.write_text(json.dumps(worker))
    if value == "":
        _check_release_run(tmp_path, 64)
    else:
        with pytest.raises(AssertionError, match="worker columns|incomplete campaign roll-up"):
            _check_release_run(tmp_path, 64)


@pytest.mark.parametrize("width", (32, 64))
@pytest.mark.parametrize("filename", ("injections.csv", "provenance.json"))
@pytest.mark.parametrize("change", ("extra", "missing", "alternate"))
def test_fleet_must_have_exactly_the_expected_producers(tmp_path, width, filename, change):
    write_evidence(tmp_path, width, "fleet", current=True)
    workers = tmp_path / "injections"
    path = workers / "0004" / filename
    if change == "missing":
        path.unlink()
    else:
        extra = workers / ("0006" if change == "extra" else "4")
        extra.mkdir()
        if filename == "injections.csv":
            write_csv(extra, [["injection_id", "error_message"], ["6", "extra record"]])
        else:
            (extra / filename).write_bytes(path.read_bytes())
    with pytest.raises(AssertionError, match="unexpected or missing"):
        _check_release_run(tmp_path, width)


@pytest.mark.parametrize("width", (32, 64))
@pytest.mark.parametrize("column", ("exit_code", "sdc_details", "state_match", "timestamp", "execution_time"))
def test_core_worker_fields_must_exist_even_when_empty(tmp_path, width, column):
    write_evidence(tmp_path, width, "fleet", current=True)
    folder = tmp_path / "injections" / "0004"
    path = folder / "provenance.json"
    worker = json.loads(path.read_text())
    with (folder / "injections.csv").open(newline="") as stream:
        header, row = csv.reader(stream)
    offset = header.index(column)
    del header[offset], row[offset]
    write_csv(folder, [header, row])
    worker["outputs"]["injections_csv"]["sha256"] = hex_file(folder / "injections.csv")
    path.write_text(json.dumps(worker))
    with pytest.raises(AssertionError, match="missing core worker columns"):
        _check_release_run(tmp_path, width)


@pytest.mark.parametrize("change", ("no_fleet", "reference", "count", "differing", "campaign"))
def test_fleet_summary_matches_the_physical_workers(tmp_path, change):
    write_evidence(tmp_path, 64, "fleet", current=True)
    path = tmp_path / "provenance.json"
    manifest = json.loads(path.read_text())
    if change == "no_fleet":
        del manifest["fleet"]
    elif change == "reference":
        manifest["fleet"]["reference_index"] = 4
    elif change == "count":
        manifest["fleet"]["indices_with_provenance"] = 5.0
    elif change == "differing":
        manifest["fleet"]["differing_indices"] = [3]
    else:
        manifest["campaign_id"] = "different"
    path.write_text(json.dumps(manifest))
    with pytest.raises(AssertionError, match="fleet"):
        _check_release_run(tmp_path, 64)


@pytest.mark.parametrize("change", ("future", "record"))
def test_each_worker_must_supply_fresh_complete_evidence(tmp_path, change):
    write_evidence(tmp_path, 64, "fleet", current=True)
    path = tmp_path / "injections" / "0004" / "provenance.json"
    worker = json.loads(path.read_text())
    if change == "future":
        worker["execution"]["started_at"] = "2999-01-01T00:00:00Z"
    else:
        worker["artifacts"]["records"]["build"]["record_key_full"] += "0"
    path.write_text(json.dumps(worker))
    with pytest.raises((ParityMismatch, AssertionError), match="verification window|campaign inputs differ"):
        _check_release_run(tmp_path, 64)


@pytest.mark.parametrize(("case", "exit_code", "message"), [
    ("single", 0, "synthetic-test-run"),
    ("fleet", 0, "synthetic-test-run"),
    ("swapped_rollup", 1, "differs from the campaign roll-up"),
    ("mismatch_32", 1, "row 1, outcome"),
    ("no_32", 1, "Set HFIM_QEMU_PARITY_RESULTS_32"),
    ("wrong_width", 1, "wrong bit_width"),
    ("wrong_elf", 1, "benchmark ELF differs"),
    ("wrong_key", 1, "campaign inputs differ"),
    ("unset", 1, "Set HFIM_QEMU_PARITY_RESULTS"),
    ("no_manifest", 1, "provenance.json"),
    ("wrong_core", 1, "different core"),
    ("stale", 1, "candidate verification window"),
    ("tampered", 1, "output digest differs"),
    ("mismatch", 1, "row 1, outcome"),
])
def test_release_gate_with_synthetic_evidence(tmp_path, case, exit_code, message):
    # Exercise the public pytest command, including default collection hooks.
    write_evidence(tmp_path, 64, case)
    legacy_width = tmp_path / "32"
    legacy_width.mkdir()
    write_evidence(legacy_width, 32, "mismatch" if case == "mismatch_32" else "single")
    env = os.environ.copy()
    env["HFIM_QEMU_PARITY_RESULTS_32"] = str(legacy_width)
    if case == "no_32":
        del env["HFIM_QEMU_PARITY_RESULTS_32"]
    env["HFIM_QEMU_PARITY_RESULTS"] = str(tmp_path)
    if case == "unset":
        del env["HFIM_QEMU_PARITY_RESULTS"]
    node = "tests/test_backend_parity.py::test_qemu_unchanged"
    flags = ["-m", "live_simulator"] if case in {"fleet", "unset"} else []
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-s", *flags, node],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert message in result.stdout


def test_version_6_changes_only_the_golden_measurement_field():
    """Measurement 6 reads 32-bit DW_OP_addr; the mmult control is a 64-bit
    ELF, so its records are version 5's with the version field alone changed."""
    for width in (32, 64):
        five = control_inputs(width, measurement="5", descriptor=_INSTALLED)
        six = control_inputs(width, measurement="6", descriptor=_INSTALLED)
        changed = {(f.category, f.name) for f in six["golden"].fingerprints
                   if f not in five["golden"].fingerprints}
        assert changed == {("measurement", "measurement_version")}
        assert six["build"] == five["build"]
