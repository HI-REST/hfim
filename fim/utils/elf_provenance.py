# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
ELF Provenance Reader - extract embedded .fim_provenance section from ELF binaries.

The build system (hfim-sdk/build.sh) stamps a JSON blob into the
.fim_provenance ELF section at build time. This module reads it back,
enabling traceability from any compiled binary to the exact source commit.

Usage:
    from fim.utils.elf_provenance import read_elf_provenance
    info = read_elf_provenance("path/to/benchmark.elf")
    # {'git_commit': 'abc123...', 'git_branch': 'main', 'git_dirty': False,
    #  'benchmark': 'quicksort_dmr', 'build_time': '2026-04-23T12:00:00Z'}

CLI:
    python3 -m fim.utils.elf_provenance path/to/benchmark.elf
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from elftools.elf.elffile import ELFFile


SECTION_NAME = ".fim_provenance"


def read_elf_provenance(elf_path: str) -> Optional[Dict[str, Any]]:
    """
    Extract the .fim_provenance JSON section from an ELF binary.

    Returns the parsed JSON dict, or None if the section doesn't exist.
    Raises ValueError if the section exists but contains invalid JSON.
    """
    try:
        with open(elf_path, 'rb') as f:
            elf = ELFFile(f)
            section = elf.get_section_by_name(SECTION_NAME)
            if section is None:
                return None
            raw = section.data()
            # Strip trailing nulls that objcopy may add
            text = raw.rstrip(b'\x00').decode('utf-8').strip()
            return json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"ELF has {SECTION_NAME} section but content is not valid JSON: {e}"
        )
    except (FileNotFoundError, Exception):
        # Not a valid ELF, file missing, or other read error - no provenance
        return None


def format_provenance(info: Dict[str, Any]) -> str:
    """Format provenance info for human-readable display."""
    if not info:
        return "No provenance embedded in ELF"

    commit = info.get('git_commit', 'unknown')
    short = commit[:8] if len(commit) >= 8 else commit
    branch = info.get('git_branch', 'unknown')
    dirty = info.get('git_dirty', False)
    benchmark = info.get('benchmark', 'unknown')
    build_time = info.get('build_time', 'unknown')

    dirty_flag = " [DIRTY]" if dirty else ""
    return (
        f"Benchmark:  {benchmark}\n"
        f"Commit:     {commit} ({short}){dirty_flag}\n"
        f"Branch:     {branch}\n"
        f"Built:      {build_time}"
    )


def verify_provenance_matches(elf_path: str, expected_commit: str) -> Dict[str, Any]:
    """
    Verify that the ELF's embedded commit matches an expected value.

    Returns a dict with:
        - passed: bool
        - embedded: the provenance dict (or None)
        - message: human-readable result
    """
    info = read_elf_provenance(elf_path)

    if info is None:
        return {
            'passed': False,
            'embedded': None,
            'message': f"No {SECTION_NAME} section found in ELF"
        }

    embedded_commit = info.get('git_commit', '')

    if embedded_commit == expected_commit:
        return {
            'passed': True,
            'embedded': info,
            'message': f"MATCH: ELF commit {embedded_commit[:8]} matches expected"
        }
    else:
        return {
            'passed': False,
            'embedded': info,
            'message': (
                f"MISMATCH: ELF built from {embedded_commit[:8]} "
                f"but expected {expected_commit[:8]}"
            )
        }


def main():
    """CLI entry point: python3 -m fim.utils.elf_provenance <elf_path>"""
    if len(sys.argv) < 2:
        print(f"Usage: python3 -m {__name__} <elf_path>")
        sys.exit(1)

    elf_path = sys.argv[1]
    if not Path(elf_path).exists():
        print(f"Error: {elf_path} not found")
        sys.exit(1)

    info = read_elf_provenance(elf_path)
    if info is None:
        print(f"No {SECTION_NAME} section found in {elf_path}")
        print("This binary was built without FIM provenance stamping.")
        sys.exit(1)

    print(format_provenance(info))
    print()
    print("Raw JSON:")
    print(json.dumps(info, indent=2))


if __name__ == '__main__':
    main()
