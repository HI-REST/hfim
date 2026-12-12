# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""provenance.json fingerprints the Golden the run was bound to (the keyed
directory of the artifact store), and verify checks those same files."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fim.campaigns.base_campaign import FaultSpec, InjectionResult
from fim.campaigns.golden_gate import GoldenBinding
from fim.scripts.run_campaign import CampaignRunner
from fim.utils.provenance import CampaignProvenance

from tests.test_run_campaign import mock_config_path, temp_dir  # noqa: F401
import shutil
from fim.scripts import run_campaign
import inspect
import fim
from tests.artifacts.realrepo import RealRepo

KEY = "g-0123456789ab"


def _sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def _keyed_golden(root):
    gdir = Path(root) / "golden" / "test_benchmark" / KEY
    gdir.mkdir(parents=True)
    (gdir / "expected_output.txt").write_text("Test output\n")
    (gdir / "trace.json").write_text(json.dumps({"total_instructions": 1000}))
    return gdir


def _run(runner, gdir, out_dir, single=False):
    spec = FaultSpec(0, 100, "register", "x10", 0)
    result = InjectionResult(1, 100, "register", "x10", 1, 0, 0)
    result.uart_output = "Test output\n"
    result.completed, result.crashed, result.exit_code = True, False, 0
    c = Mock()
    c.campaign_id = "c1"
    c.output_dir = str(out_dir)
    c.elf_path = "missing.elf"
    c.resolved_simulator = None
    c.faultlist = [spec]
    c.build_faultlist.return_value = [spec]
    c._run_single_injection_from_spec.return_value = result
    c.run_context = SimpleNamespace(golden_dir=str(gdir), golden_key=KEY,
                                    checkpoint_dir=None)
    c.golden_binding = GoldenBinding(golden_dir=gdir, golden_key=KEY,
                                     build=None, golden=None)
    with patch.object(runner, "_create_campaign", return_value=c):
        if single:
            from fim.utils.injection_file_writer import InjectionFileWriter
            c.injection_file_writer = InjectionFileWriter(str(out_dir), {})
            runner.run_single_index(0)
        else:
            runner.run()


def test_full_run_records_and_verifies_the_bound_golden(mock_config_path, temp_dir):  # noqa: F811
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        gdir = _keyed_golden(temp_dir)
        out = Path(temp_dir) / "results" / "c1"
        out.mkdir(parents=True)
        _run(CampaignRunner(mock_config_path), gdir, out)
        manifest = json.loads((out / "provenance.json").read_text())
        golden = manifest["inputs"]["golden_run"]
        assert golden["trace_json"] == _sha(gdir / "trace.json")
        assert golden["expected_output_txt"] == _sha(gdir / "expected_output.txt")

        report = CampaignProvenance.verify(str(out / "provenance.json"))
        checked = {c["name"]: c["passed"] for c in report["checks"]}
        assert checked["golden_trace_json"] is True
        assert checked["golden_expected_output_txt"] is True
        assert not [w for w in report["warnings"] if "Golden artifact" in w]

        # A Golden retaken in place is reported, not silently accepted.
        (gdir / "expected_output.txt").write_text("Other output\n")
        report = CampaignProvenance.verify(str(out / "provenance.json"))
        checked = {c["name"]: c["passed"] for c in report["checks"]}
        assert checked["golden_expected_output_txt"] is False
    finally:
        os.chdir(cwd)


def test_single_index_records_the_bound_golden(mock_config_path, temp_dir):  # noqa: F811
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        gdir = _keyed_golden(temp_dir)
        out = Path(temp_dir) / "results" / "c1"
        out.mkdir(parents=True)
        _run(CampaignRunner(mock_config_path), gdir, out, single=True)
        manifest = json.loads((out / "injections" / "0001" / "provenance.json").read_text())
        assert manifest["inputs"]["golden_run"]["trace_json"] == _sha(gdir / "trace.json")
    finally:
        os.chdir(cwd)


def test_keyed_manifest_never_verifies_an_unrelated_legacy_golden(
        mock_config_path,temp_dir,monkeypatch):
    from tests.test_provenance_golden import _keyed_golden, _run
    monkeypatch.chdir(temp_dir)
    root = Path(temp_dir)
    import fim
    shutil.copyfile(Path(fim.__file__).parent.parent/"tests/rb/fixtures/checksum_riscv64_a.elf",
                    root/"missing.elf")
    gdir = _keyed_golden(temp_dir)
    output = root/"results"/"c1"
    output.mkdir(parents=True)
    _run(run_campaign.CampaignRunner(mock_config_path),gdir,output)
    # Archive from another host: the Golden named by the manifest cannot
    # be reached, while a pre-record-era Golden for the same benchmark exists.
    gdir.rename(root/"away")
    unrelated = gdir.parent/"trace.json"
    unrelated.write_text('{"total_instructions": 9}')
    report = CampaignProvenance.verify(str(output/"provenance.json"))
    checks=[c for c in report["checks"] if c["name"]=="golden_trace_json"]
    print("keyed directory unavailable, unrelated legacy trace present:", checks)
    assert not checks


def test_verification_finds_corrupt_keyed_golden_in_relocated_workspace(tmp_path, monkeypatch):
    repo = RealRepo(tmp_path, monkeypatch)
    current = tmp_path / "old-workspace"
    moved = tmp_path / "current-workspace"
    monkeypatch.setenv("HFIM_WORKSPACE", str(current))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    repo.build()
    elf = repo.root / repo.elf
    fixture = Path(fim.__file__).resolve().parents[1] / "tests/rb/fixtures/checksum_riscv64_a.elf"
    shutil.copyfile(fixture, elf)
    original = repo.measure()
    config = dict(repo.svc().loader.load(repo.path()).config)
    if "golden_dir" in inspect.signature(CampaignProvenance).parameters:
        kwargs = {"golden_dir": str(original)}
    else:
        config["golden_dir"] = str(original)
        kwargs = {}
    prov = CampaignProvenance("portable", config, str(repo.path()), str(elf), **kwargs)
    prov.record_artifacts({"golden_key": original.name})
    results = repo.root / "injections.csv"
    results.write_text("injection_id,outcome\n1,masked\n")
    prov.finalize(results_csv_path=str(results), num_completed=1, num_failed=0)
    manifest = repo.root / "provenance.json"
    prov.save(str(manifest))
    assert json.loads(manifest.read_text())["inputs"]["golden_run"]["trace_json"]
    current.rename(moved)
    monkeypatch.setenv("HFIM_WORKSPACE", str(moved))
    reachable = repo.svc().verify_golden(repo.request())
    assert reachable == moved / "golden" / "app" / original.name
    (reachable / "trace.json").write_text('{"total_instructions": 999}\n')
    report = CampaignProvenance.verify(str(manifest))
    checks = {c["name"]: c["passed"] for c in report["checks"]}
    print("bound key:", reachable.name, "Golden trace check:", checks.get("golden_trace_json"),
          "overall:", report["passed"], "Golden warnings:", [w for w in report["warnings"] if "golden" in w.lower()])
    assert checks.get("golden_trace_json") is False
    assert report["passed"] is False
