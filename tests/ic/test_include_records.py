# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Records and Provenance of included files.

The Records keep keying on resolved values by group, so a comment edit in
an included file changes no Record Key and a value edit changes the key of
that value's group. Provenance lists every file of the include chain with
its content hash.
"""
import warnings
from pathlib import Path

import pytest

from fim.core.artifacts.records import sha256_bytes
from fim.utils.config import load_config
from tests.artifacts.realrepo import RealRepo

SHARED = "campaigns/app/app.yaml"
OBSERVABLES = ("observable_outputs:\n  comparison: exact\n  variables:\n"
               "    - {name: result, type: uint32_t}\n")


@pytest.fixture
def real(tmp_path, monkeypatch):
    return RealRepo(tmp_path, monkeypatch, kind="template")


@pytest.fixture
def sdk(tmp_path, monkeypatch):
    repo = RealRepo(tmp_path, monkeypatch, kind="sdk")
    repo.write_sdk("1.3.0")
    return repo


def keys(repo) -> dict:
    svc, req = repo.svc(), repo.request()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return {kind: svc.record(kind, req).key for kind in ("build", "golden", "campaign")}


def edit(repo, rel: str, before: str, after: str) -> None:
    p = repo.root / rel
    text = p.read_text()
    assert before in text, (rel, before)
    p.write_text(text.replace(before, after))


# -- a comment changes nothing; a value moves the key of its group --------------

def test_a_comment_edit_in_an_included_file_moves_no_key(real):
    before = keys(real)
    p = real.root / SHARED
    p.write_text("# what every campaign of app shares\n" + p.read_text() + "# end\n")
    assert keys(real) == before


@pytest.mark.parametrize("line,moved", [
    ("detection_string: DMR MISMATCH\n", {"golden", "campaign"}),     # Execution Setup
    ("crash_patterns: [FATAL]\n", {"campaign"}),                        # Injection Plan
    ("description: shared by every app campaign\n", set()),             # Neutral
])
def test_a_value_edit_moves_exactly_the_key_of_its_group(real, line, moved):
    """A Golden Record names its Build's key and a Campaign Record its
    Golden's, so a key moves with every key below it, and none above."""
    before = keys(real)
    p = real.root / SHARED
    p.write_text(p.read_text() + line)
    after = keys(real)
    assert {k for k in before if before[k] != after[k]} == moved


def test_an_included_build_setting_moves_the_build_key(sdk):
    before = keys(sdk)
    p = sdk.root / SHARED
    p.write_text(p.read_text() + "build_optflag: O2\n")
    after = keys(sdk)
    assert {k for k in before if before[k] != after[k]} == {"build", "golden", "campaign"}


# -- Provenance lists the chain ---------------------------------------------------

def _provenance(repo):
    from fim.utils.provenance import CampaignProvenance
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config = load_config(str(repo.path()))
    return CampaignProvenance("app_1", config, str(repo.path()),
                              str(repo.root / repo.elf))._input_hashes


def test_provenance_lists_every_chain_file_with_its_hash(real):
    real.write("campaigns/shared/platform.yaml", "crash_patterns: [FATAL]\n")
    edit(real, SHARED, "benchmark: app\n", "benchmark: app\ninclude: ../shared/platform.yaml\n")
    inputs = _provenance(real)
    chain = ["campaigns/app/app.yaml", "campaigns/shared/platform.yaml"]
    assert inputs["included_files"] == [
        {"path": rel, "sha256": sha256_bytes((real.root / rel).read_bytes())} for rel in chain]
    assert "benchmark_contract" not in inputs


def test_an_edit_to_a_shared_file_is_visible_in_provenance_not_in_the_keys(real):
    real.write("campaigns/shared/platform.yaml", "crash_patterns: [FATAL]\n")
    edit(real, SHARED, "benchmark: app\n", "benchmark: app\ninclude: ../shared/platform.yaml\n")
    before, k = _provenance(real)["included_files"], keys(real)
    real.write("campaigns/shared/platform.yaml", "# the board's crash text\ncrash_patterns: [FATAL]\n")
    after = _provenance(real)["included_files"]
    assert before[0] == after[0] and before[1]["sha256"] != after[1]["sha256"]
    assert keys(real) == k
