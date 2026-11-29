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
from tests.test_backend_parity import _RELEASE_CAMPAIGN_KEYS, _RELEASE_ELF_SHA256
from tests.tools.compare_qemu_baseline import BASELINES, REPO, main


def write_csv(directory, rows):
    with (directory / "injections.csv").open("w", newline="") as stream:
        csv.writer(stream).writerows(rows)


def candidate_rows(bit_width):
    with BASELINES[bit_width].open(newline="") as stream:
        header, *rows = csv.reader(stream)
    return [
        [*header, "timestamp", "execution_time", "error_message"],
        *[[*row, "synthetic time", "1.23", "synthetic,\nmessage"] for row in rows],
    ]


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


def write_evidence(tmp_path, bit_width, case):
    rows = candidate_rows(bit_width)
    if case == "mismatch":
        rows[1][rows[0].index("outcome")] = "sdc"
    write_csv(tmp_path, rows)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = {
        "campaign_id": "synthetic-test-run",
        "toolchain": {"fim": {"source_tree_sha256": hex_tree(REPO / "fim")},
                      "qemu_resolved": {"qemu_path": "qemu-system-riscv64",
                                        "simulator": "hfim-sim-qemu@9.2.4", "form": "native"}},
        "inputs": {"benchmark": {"elf_path": "mmult_riscv64.elf", "elf_sha256": _RELEASE_ELF_SHA256}},
        "artifacts": {"campaign_key": _RELEASE_CAMPAIGN_KEYS[bit_width]},
        "parameters": {"seed": 42, "num_injections": 5, "injection_mode": "icount", "bit_width": bit_width},
        "outputs": {"injections_csv": {"sha256": hex_file(tmp_path / "injections.csv")}},
        "execution": {"started_at": now},
    }
    if case in {"fleet", "swapped_rollup"}:
        for number, row in enumerate(rows[1:], 1):
            index = tmp_path / "injections" / f"{number:04d}"
            index.mkdir(parents=True)
            write_csv(index, [rows[0], row])
            manifest["outputs"]["injections_csv"]["sha256"] = hex_file(index / "injections.csv")
            (index / "provenance.json").write_text(json.dumps(manifest))
        del manifest["outputs"], manifest["execution"]
        manifest["fleet"] = {"consistent": True, "indices_with_provenance": 5}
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
