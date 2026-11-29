# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Compare a result directory's injections.csv to the QEMU mmult baseline.

    python3 -m tests.tools.compare_qemu_baseline <results_dir> [32|64]

This CLI checks CSV contents. For release evidence, use test_qemu_unchanged,
which also verifies the run's provenance.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "qemu-1.15.4"
BASELINES = {32: FIXTURES / "mmult-32.csv", 64: FIXTURES / "mmult-64.csv"}
VOLATILE = {"timestamp", "execution_time", "error_message"}


def stable_rows(csv_path: Path) -> list[list[str]]:
    with csv_path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        header = next(reader, [])
        if not header or "" in header or len(set(header)) != len(header):
            raise ValueError(f"{csv_path}: empty or duplicate column name, or missing header")
        keep = [i for i, name in enumerate(header) if name not in VOLATILE]
        rows = [[header[i] for i in keep]]
        for row in reader:
            if len(row) != len(header):
                raise ValueError(
                    f"{csv_path}:{reader.line_num}: expected {len(header)} fields, got {len(row)}"
                )
            rows.append([row[i] for i in keep])
        if len(rows) == 1:
            raise ValueError(f"{csv_path}: no injection rows")
        return rows


class ParityMismatch(ValueError):
    """The CSV is readable but differs from the stable baseline."""


def compare_results(results_dir: Path, bit_width: int = 64) -> int:
    """Return the matching injection count or raise with the first difference."""
    fresh_csv = results_dir / "injections.csv"
    header, *expected = stable_rows(BASELINES[bit_width])
    fresh_header, *actual = stable_rows(fresh_csv)
    if header != fresh_header:
        raise ParityMismatch(
            f"{fresh_csv}: stable header differs\nexpected {header}\nactual   {fresh_header}"
        )
    if len(expected) != len(actual):
        raise ParityMismatch(f"{fresh_csv}: expected {len(expected)} injections, got {len(actual)}")
    for number, (before, after) in enumerate(zip(expected, actual), 1):
        for column, old, new in zip(header, before, after):
            if old != new:
                raise ParityMismatch(
                    f"{fresh_csv}: injection row {number}, {column}: expected {old!r}, got {new!r}"
                )
    return len(actual)


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3) or (len(argv) == 3 and argv[2] not in {"32", "64"}):
        print(__doc__, file=sys.stderr)
        return 2
    results_dir = Path(argv[1]).expanduser().resolve()
    bit_width = int(argv[2]) if len(argv) == 3 else 64
    try:
        count = compare_results(results_dir, bit_width)
    except ParityMismatch as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, csv.Error) as exc:
        print(f"FAIL: {results_dir}: {exc}", file=sys.stderr)
        return 2
    print(f"CSV match: {count} injections in {results_dir} agree with {BASELINES[bit_width]} (stable columns)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
