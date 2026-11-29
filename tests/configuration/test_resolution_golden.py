# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Resolver gives the pinned values.

resolution_golden.json holds, for every campaign file inside hfim (the
fixture repository under fixtures/resolution_repo, which states a value in
each Source kind, and fim/configs), the configuration load_config returns.
Any change to a value must change this file in the same commit, which makes
it visible in review.

Regenerate (only when a value is meant to change):
    .venv/bin/python3 -m tests.configuration.test_resolution_golden --regen
"""

import json
import os
import sys
import warnings
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).with_name("fixtures") / "resolution_repo"
GOLDEN = Path(__file__).with_name("resolution_golden.json")

# The commented template has no campaign to resolve.
LOCAL_ONLY = {"template.yaml"}

CASES = (
    [("fixture", FIXTURE, f"campaigns/{p.name}", None)
     for p in sorted((FIXTURE / "campaigns").glob("*.yaml"))]
    + [("fixture", FIXTURE, "campaigns/register.yaml", {"num_workers": 6})]
    + [("core", ROOT, f"fim/configs/{p.name}", None)
       for p in sorted((ROOT / "fim/configs").glob("*.yaml")) if p.name not in LOCAL_ONLY]
)


def _portable(value, base: Path):
    """Absolute paths inside the repository, written relative to it."""
    if isinstance(value, dict):
        return {k: _portable(v, base) for k, v in value.items()}
    if isinstance(value, list):
        return [_portable(v, base) for v in value]
    if isinstance(value, str) and value.startswith(str(base)):
        return "<repo>" + value[len(str(base)):]
    return value


def resolve(base: Path, rel: str, options=None):
    from fim.utils.config import load_config
    cwd = os.getcwd()
    os.chdir(base)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            config = load_config(rel, options)
    finally:
        os.chdir(cwd)
    return _portable(json.loads(json.dumps(config, default=str)), base.resolve())


def _name(case):
    kind, _, rel, options = case
    return f"{kind}:{rel}" + (f"+{json.dumps(options, sort_keys=True)}" if options else "")


def regen() -> None:
    out = {_name(c): resolve(c[1], c[2], c[3]) for c in CASES}
    GOLDEN.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    print(f"{GOLDEN}: {len(out)} resolutions")


@pytest.mark.parametrize("case", CASES, ids=_name)
def test_resolution_matches_the_golden(case, monkeypatch):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    golden = json.loads(GOLDEN.read_text())
    assert resolve(case[1], case[2], case[3]) == golden[_name(case)]


def test_every_case_has_a_golden():
    assert sorted(json.loads(GOLDEN.read_text())) == sorted(_name(c) for c in CASES)


if __name__ == "__main__" and "--regen" in sys.argv:
    regen()
