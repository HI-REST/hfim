# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The user journeys, the invariants that need hfim wired, and the CLI
rules for --no-build/--no-golden and --explain.

The journeys run the real path: `fim.cli._prepare_campaign` plans, builds
with the template's own build script, and measures through
`run_golden.main`, with the golden run itself faked (no QEMU).
"""
import json
import sys
from pathlib import Path

import pytest

from fim.core.artifacts import MEASUREMENT_VERSION
from fim.core.artifacts.records import compare_provenance
from tests.artifacts.conftest import keys, kinds, make_service
from tests.artifacts.realrepo import fake_golden_run, tree_state


@pytest.fixture
def no_qemu(monkeypatch):
    import fim.scripts.run_golden as rg
    fake_golden_run.calls = []
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    return fake_golden_run


def prepare(real, name="c", **kw):
    from fim.cli import _prepare_campaign
    return _prepare_campaign(str(real.path(name)), build=kw.pop("build", True),
                             golden=kw.pop("golden", True), **kw)


def golden_keys(real):
    root = real.golden_root()
    return sorted(d.name for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")) \
        if root.is_dir() else []


# -- Journeys ------------------------------------------------------------------

def test_first_campaign_docker_form(real, no_qemu):
    assert dict(real.plan().kinds()) == {"build": "build", "golden": "measure_golden"}
    assert prepare(real) == 0
    key = real.keys()["golden"]
    record = json.loads((real.golden_root() / key / "input-record.json").read_text())
    sim = [f for f in record["fingerprints"] if f["category"] == "simulator"]
    assert sim and sim[0]["value"].startswith("image:")
    assert all(a == "reuse" for a in real.kinds().values())


def test_second_campaign_other_num_cores(real, no_qemu):
    assert prepare(real) == 0
    real.campaign("four", num_cores=4)
    assert prepare(real, "four") == 0
    assert len(golden_keys(real)) == 2
    calls = len(no_qemu.calls)
    assert prepare(real) == 0                       # the first one again
    assert len(no_qemu.calls) == calls
    assert all(a == "reuse" for a in real.kinds().values())


def test_edit_a_benchmark_source(real, no_qemu):
    assert prepare(real) == 0
    old_key = golden_keys(real)[0]
    before = tree_state(real.golden_root() / old_key)
    real.write("benchmarks/app/src/main.c", "int main(void) { return 2; }\n")
    assert dict(real.plan().kinds()) == {"build": "build", "golden": "measure_golden"}
    assert prepare(real) == 0
    assert len(golden_keys(real)) == 2
    assert tree_state(real.golden_root() / old_key) == before


def test_template_update_of_shared_source(real, no_qemu):
    real.write("benchmarks/app2/src/main.c", "int main(void) { return 3; }\n")
    real.write("campaigns/app2/app2.yaml",
               (real.root / "campaigns/app/app.yaml").read_text().replace("app", "app2"))
    real.campaign("two", benchmark="app2", include="app2/app2.yaml",
                  elf_path="build/app2/zephyr.elf",
                  firmware_path="build/app2/hss.elf", sd_image_path="build/app2/sd.img")
    assert prepare(real) == 0 and prepare(real, "two") == 0
    real.write("benchmarks/common/fim.c", "void fim_exit(int c) { for (;;); }\n")
    assert real.kinds("c")["build"] == "build"
    assert real.kinds("two")["build"] == "build"


def test_template_update_of_board_yaml(real, no_qemu):
    assert prepare(real) == 0
    real.board["emulation"]["boot_seconds"] = 120
    real.write_board()
    assert all(a == "reuse" for a in real.kinds().values())
    real.board["emulation"]["exit_device"] = "sifive_test"
    real.write_board()
    assert dict(real.plan().kinds()) == {"build": "reuse", "golden": "measure_golden"}


def test_simulator_rebuilt_same_version(real, no_qemu):
    real.campaign(checkpoint={"anchor": "fim_init"})
    assert prepare(real) == 0
    real.image_id = "sha256:image-rebuilt"
    k = real.kinds()
    assert k == {"build": "reuse", "golden": "measure_golden", "checkpoint": "take_checkpoint"}


def test_sdk_start_s_changed(sdk):
    sdk.write("startup/riscv64/start.S", "_start: j main\n")
    sdk.ready()
    sdk.write("startup/riscv64/start.S", "_start: csrw mstatus, zero\n j main\n")
    assert sdk.kinds()["build"] == "build"


def test_measurement_version_raised(repo, svc):
    repo.build(svc)
    repo.measure(svc)
    later = make_service(repo, measurement_version=MEASUREMENT_VERSION + 1)
    assert dict(later.plan(repo.request()).kinds())["golden"] == "measure_golden"
    newer_core = make_service(repo, core_version="9.9.9")
    assert all(a == "reuse" for a in dict(newer_core.plan(repo.request()).kinds()).values())


def test_parallel_worker_refuses_another_golden(real, no_qemu):
    from fim.campaigns.golden_gate import GoldenGateError, bind_golden
    assert prepare(real) == 0
    config = dict(real.campaigns["c"])
    with pytest.raises(GoldenGateError, match="refused before any injection"):
        bind_golden(str(real.path()), config, service=real.svc(),
                    expected_key="0123456789abcdef")
    assert bind_golden(str(real.path()), config, service=real.svc(),
                       expected_key=real.keys()["golden"]).golden_key == \
        real.keys()["golden"]


def _old_results(real, build_key):
    d = real.root / "results" / "old"
    d.mkdir(parents=True)
    (d / "provenance.json").write_text(json.dumps({"artifacts": {"build_key": build_key}}))
    return real.write("results/old/injections.csv", "injection_id,instruction_count\n1,100\n")


def test_faultlist_replay_against_another_build(real, no_qemu):
    from fim.campaigns.golden_gate import GoldenGateError, bind_golden
    assert prepare(real) == 0
    csv = _old_results(real, "aaaaaaaaaaaaaaaa")
    real.campaign(faultlist_csv=str(csv))
    with pytest.raises(GoldenGateError, match="drawn from Build aaaaaaaaaaaaaaaa"):
        bind_golden(str(real.path()), dict(real.campaigns["c"]), service=real.svc())
    config = dict(real.campaigns["c"])
    binding = bind_golden(str(real.path()), config, service=real.svc(), allow_stale=True)
    prov = binding.provenance()
    assert prov["faultlist"]["build_key"] == "aaaaaaaaaaaaaaaa"
    assert prov["faultlist"]["current_build_key"] == real.keys()["build"]
    assert "faultlist from Build" in prov["allowed_stale"]


def test_provenance_and_comparison(real, no_qemu):
    from fim.campaigns.golden_gate import bind_golden
    real.campaign(checkpoint={"anchor": "fim_init"})
    assert prepare(real) == 0
    first = bind_golden(str(real.path()), dict(real.campaigns["c"]),
                        service=real.svc()).provenance()
    assert set(first["records"]) == {"build", "golden", "checkpoint", "campaign"}
    real.campaign("four", num_cores=4)
    assert prepare(real, "four") == 0
    second = bind_golden(str(real.path("four")), dict(real.campaigns["four"]),
                         service=real.svc("four")).provenance()
    diffs = compare_provenance({"artifacts": first}, {"artifacts": second})
    assert "build" not in diffs
    assert any(d.name == "num_cores" for d in diffs["golden"])


# -- Invariants that need hfim wired -----------------------------------------

def test_refuse_on_every_entry_point(real, no_qemu, capsys):
    from fim.campaigns.base_campaign import CampaignSetupError
    from fim.campaigns.golden_gate import GoldenGateError, bind_golden
    from fim.campaigns.register_campaign import RegisterCampaign
    assert prepare(real) == 0
    real.campaign(num_cores=4)                         # its Golden does not exist
    # hfim run without measuring
    assert prepare(real, golden=False) == 1
    assert "refuse" in capsys.readouterr().out
    # python -m fim.scripts.run_campaign (BaseCampaign.setup)
    with pytest.raises(CampaignSetupError):
        RegisterCampaign(str(real.path()))._bind_golden()
    # a worker (the same gate, with the planned key)
    with pytest.raises(GoldenGateError):
        bind_golden(str(real.path()), dict(real.campaigns["c"]), service=real.svc())


def test_inject_index_job_refuses_a_key_mismatch(real, no_qemu, monkeypatch, capsys):
    from fim.scripts import run_campaign
    assert prepare(real) == 0
    monkeypatch.setattr(sys, "argv", ["run_campaign", str(real.path()), "--inject-index", "0",
                                      "--golden-key", "0123456789abcdef"])
    with pytest.raises(SystemExit) as e:
        run_campaign.main()
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "refused before any injection" in err
    assert not (real.root / "results").exists() or not list((real.root / "results").rglob(
        "injections.csv"))


def test_provenance_names_the_keys(real, no_qemu, tmp_path):
    from fim.campaigns.golden_gate import bind_golden
    from fim.utils.provenance import CampaignProvenance
    assert prepare(real) == 0
    config = dict(real.campaigns["c"])
    binding = bind_golden(str(real.path()), config, service=real.svc())
    prov = CampaignProvenance("cid", config, str(real.path()), str(real.root / real.elf))
    prov.record_artifacts(binding.provenance())
    manifest = prov.finalize()
    from fim.core.artifacts.hashing import hex_file
    assert manifest["artifacts"]["golden_dir"] == str(binding.golden_dir)
    assert manifest["inputs"]["golden_run"]["trace_json"] == hex_file(
        str(binding.golden_dir / "trace.json"))
    k = real.keys()
    assert manifest["artifacts"]["build_key"] == k["build"]
    assert manifest["artifacts"]["golden_key"] == k["golden"]
    assert manifest["artifacts"]["records"]["golden"]["record_key_full"].startswith("sha256:")


# -- CLI rules ---------------------------------------------------------------

def test_no_build_or_no_golden_refuses_unless_allow_stale(real, no_qemu, capsys):
    assert prepare(real) == 0
    real.write("benchmarks/app/src/main.c", "int main(void) { return 9; }\n")
    assert prepare(real, build=False) == 1
    out = capsys.readouterr().out
    assert "refuse" in out and "benchmark_source" in out
    plan = real.plan(allow_build=False, allow_golden=False, allow_stale=True)
    assert plan.action("build").allowed_stale and not plan.refused


def test_explain_prints_the_plan_and_changes_nothing(real, no_qemu, capsys):
    before = tree_state(real.root)
    assert prepare(real, explain=True) == 0
    out = capsys.readouterr().out
    assert "app: build: build" in out and '"actions"' in out
    assert tree_state(real.root) == before
    assert no_qemu.calls == []
