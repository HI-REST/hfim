#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""Cache-ECC quartet driver.

Writes the four campaign files of the cache-ECC quartet into the
campaigns/ directory of a campaign repository, prints the `hfim run`
command of each, and writes a manifest JSON skeleton at
results/ecc_quartets/<quartet_id>/manifest.json.

It does not run the campaigns. After the four runs finish:
  1. Set each arm's `path` in the manifest to the campaign's result
     directory (results/<benchmark>_ecc_<arm>_<timestamp>).
  2. Run `python3 -m pytest tests/test_ecc_quartet.py -m live_simulator`
     to validate.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

import yaml

from fim.analysis.ecc_quartet import build_quartet_overrides


def main():
    parser = argparse.ArgumentParser(
        description="Cache-ECC quartet driver: write the four campaign files."
    )
    parser.add_argument("benchmark", help="benchmark name (e.g. fibonacci)")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("-n", type=int, default=20,
                        help="injections per arm")
    parser.add_argument("--cpu-model", default="TimingSimpleCPU")
    parser.add_argument("--campaigns-dir", default="campaigns",
                        help="where the campaign files go (default: campaigns)")
    parser.add_argument("--output-root", default="results/ecc_quartets")
    args = parser.parse_args()

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    quartet_id = f"{args.benchmark}_seed{args.seed}_{timestamp}"

    arms = build_quartet_overrides(
        args.benchmark,
        seed=args.seed,
        n=args.n,
        cpu_model=args.cpu_model,
    )

    campaigns_dir = Path(args.campaigns_dir)
    campaigns_dir.mkdir(parents=True, exist_ok=True)
    files = {}
    for arm, keys in arms.items():
        path = campaigns_dir / f"{args.benchmark}_ecc_{arm}.yaml"
        path.write_text(yaml.safe_dump(keys, sort_keys=False))
        files[arm] = path

    out_root = Path(args.output_root) / quartet_id
    out_root.mkdir(parents=True, exist_ok=True)

    manifest = {
        "quartet_id": quartet_id,
        "benchmark": args.benchmark,
        "seed": args.seed,
        "n_per_arm": args.n,
        "cpu_model": args.cpu_model,
        "campaigns": {
            arm: {
                "campaign": str(files[arm]),
                "path": "FILL_ME_IN_AFTER_RUN",
                "gem5_opt_sha": "FILL_ME_IN",
            }
            for arm in arms
        },
        "created_at": datetime.now().isoformat(),
    }
    manifest_path = out_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2))

    print(f"Quartet manifest: {manifest_path}")
    print()
    print("Run the four campaigns, then set each arm's `path` in the manifest:")
    for arm, path in files.items():
        print(f"  # {arm}")
        print(f"  hfim run --on <server> {path}")
        print()


if __name__ == "__main__":
    main()
