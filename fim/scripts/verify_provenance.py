#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
Provenance Verification Script for FIM.

Verifies that a campaign's recorded provenance matches the current state
of all input artifacts, toolchain binaries, and output files.

Usage:
    verify_provenance.py <campaign_id> [--results-dir <dir>]
"""

import argparse
import os
import sys
from pathlib import Path

# Add FIM package to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fim.utils.provenance import CampaignProvenance, ProvenanceError


def main():
    parser = argparse.ArgumentParser(
        description="Verify provenance of a FIM campaign result"
    )
    parser.add_argument(
        'campaign_id',
        help='Campaign identifier (results directory name)'
    )
    parser.add_argument(
        '--results-dir',
        default='results',
        help='Results directory (default: results)'
    )

    args = parser.parse_args()

    # Locate provenance.json
    manifest_path = os.path.join(
        args.results_dir, args.campaign_id, 'provenance.json'
    )

    if not os.path.isfile(manifest_path):
        print(f"ERROR: Provenance manifest not found: {manifest_path}", file=sys.stderr)
        print(f"This campaign may pre-date provenance support.", file=sys.stderr)
        sys.exit(1)

    try:
        result = CampaignProvenance.verify(manifest_path)
        print(CampaignProvenance.format_verification(result))
        sys.exit(0 if result['passed'] else 1)
    except ProvenanceError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
