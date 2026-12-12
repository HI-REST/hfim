# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A fleet campaign's merged provenance.json has the sections of a local
one (outputs, execution, environment, integrity) and passes verify."""

import csv
import json
import os

import pytest

from fim.analysis.consolidate import consolidate
from fim.utils.provenance import CampaignProvenance

CONFIG = {"benchmark": "b", "seed": 1, "fault_model": "single_bit_flip",
          "num_injections": 3}
OUTCOMES = {1: "masked", 2: "infrastructure_failure", 3: "sdc"}


def _index(out, i, outcome, config_path):
    d = os.path.join(out, "injections", f"{i:04d}")
    os.makedirs(d)
    csv_path = os.path.join(d, "injections.csv")
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["injection_id", "instruction_count", "target_type",
                                          "target_name", "bit_position", "outcome",
                                          "execution_time"])
        w.writeheader()
        w.writerow({"injection_id": i, "instruction_count": 100 * i,
                    "target_type": "register", "target_name": "x10",
                    "bit_position": 0, "outcome": outcome, "execution_time": "1.000"})
    prov = CampaignProvenance("c1", CONFIG, config_path, "missing.elf")
    failed = 1 if outcome == "infrastructure_failure" else 0
    prov.finalize(results_csv_path=csv_path, num_completed=1 - failed, num_failed=failed)
    prov.save(os.path.join(d, "provenance.json"))


def test_fleet_provenance_has_local_sections_and_verifies(tmp_path):
    out = str(tmp_path / "c1")
    config_path = str(tmp_path / "campaign.yaml")
    with open(config_path, "w") as f:
        f.write("benchmark: b\n")
    for i, outcome in OUTCOMES.items():
        _index(out, i, outcome, config_path)
    with open(os.path.join(out, "faultlist.json"), "w") as f:
        json.dump({"faults": []}, f)

    consolidate(out, dict(CONFIG), "c1", 3)

    path = os.path.join(out, "provenance.json")
    manifest = json.load(open(path))
    for section in ("outputs", "execution", "environment", "integrity"):
        assert section in manifest, section
    assert manifest["execution"]["injections_completed"] == 2
    assert manifest["execution"]["injections_failed"] == 1
    assert {"injections_csv", "report_tsv", "faultlist_json"} <= set(manifest["outputs"])

    report = CampaignProvenance.verify(path)
    checks = {c["name"]: c["passed"] for c in report["checks"]}
    assert checks["manifest_integrity"] is True
    assert checks["content_hash"] is True
    assert checks["output_injections_csv"] is True

    # The merged result edited after the fact no longer verifies.
    with open(os.path.join(out, "injections.csv"), "a") as f:
        f.write("4,400,register,x10,0,masked,1.000\n")
    checks = {c["name"]: c["passed"]
              for c in CampaignProvenance.verify(path)["checks"]}
    assert checks["output_injections_csv"] is False


@pytest.mark.parametrize("producer_kept", [True, False])
def test_a_fetched_fleet_copy_verifies_its_own_csv(tmp_path, producer_kept):
    """verify reads the outputs beside the manifest it is given: an edit to
    a fetched copy fails whether or not the producer's directory is still
    there."""
    import shutil
    server = tmp_path / "server" / "results" / "c1"
    cfg_file = tmp_path / "campaign.yaml"
    cfg_file.write_text("benchmark: b\n")
    _index(str(server), 1, "masked", str(cfg_file))
    consolidate(str(server), dict(CONFIG), "c1", 1)
    fetched = tmp_path / "download" / "c1"
    shutil.copytree(server, fetched)
    assert CampaignProvenance.verify(str(fetched / "provenance.json"))["passed"]
    if not producer_kept:
        server.rename(tmp_path / "archived")
    out = fetched / "injections.csv"
    out.write_text(out.read_text().replace("masked", "sdc"))
    assert not CampaignProvenance.verify(str(fetched / "provenance.json"))["passed"]
