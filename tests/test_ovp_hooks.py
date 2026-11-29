# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The lifecycle hooks on an OVP replay
campaign run as one Campaign Job (run_golden then run_campaign, the
protocol-v1 fake driver), against QEMU's sequential semantics.

Each hook records id, point and outcome to its native hook_<point>.log and,
in order, to one events file. The tests cover order and cardinality, a
failing injection_end, no hooks, lifecycle_off and a staged backend, and a
coprocess that is never started."""
import csv

import pytest
import yaml

from tests.ovp_support import install_package
from tests.test_ovp_outputs import _repo, _run


def _campaign(tmp_path, monkeypatch, extra=None):
    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40,
                                            "corrupt_on_bits": [3]})
    root, elf = _repo(tmp_path)
    cfg_p = root / "campaigns" / "ovp.yaml"
    cfg = yaml.safe_load(cfg_p.read_text())
    cfg.update(extra or {})
    cfg_p.write_text(yaml.safe_dump(cfg))
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    r = _run(root, "fim.scripts.run_campaign", "campaigns/ovp.yaml")
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert r.returncode == 0 and len(out) == 1, r.stdout[-3000:] + r.stderr[-3000:]
    with open(out[0] / "injections.csv", newline="") as f:
        rows = {int(x["injection_id"]): x for x in csv.DictReader(f)}
    return out[0], rows, g.stdout + g.stderr + r.stdout + r.stderr


def _hooks(fail_end=None):
    tee = "| tee -a {campaign_outdir}/hook_events.txt"
    end = f"echo {{injection_id}} injection_end {{outcome}} {tee}"
    if fail_end:
        end += f"; test {{injection_id}} != {fail_end}"
    return {"hooks": {"campaign_start": f"echo - campaign_start - {tee}",
                      "injection_start": f"echo {{injection_id}} injection_start - {tee}",
                      "injection_end": end,
                      "campaign_end": f"echo - campaign_end - {tee}"}}


def _events(out):
    p = out / "hook_events.txt"
    return p.read_text().splitlines() if p.is_file() else None


def _native(out):
    return {str(p.relative_to(out)): p.read_text().splitlines() for p in sorted(out.rglob("hook_*.log"))}


# The fake repository's three rows: a0 bit 3 corrupts (sdc), t6 and ra masked.
OUTCOMES = ["sdc", "masked", "masked"]


def _expected(outcomes):
    return (["- campaign_start -"] + [f"{i} injection_start -" for i in (1, 2, 3)]
            + [f"{i} injection_end {o}" for i, o in enumerate(outcomes, 1)] + ["- campaign_end -"])


def test_hooks_in_qemu_order(tmp_path, monkeypatch):
    """Once each, in QEMU's order; injection_end with the final outcome,
    no provisional `completed`; every native log one line equal to its event."""
    out, rows, _ = _campaign(tmp_path, monkeypatch, _hooks())
    assert _events(out) == _expected(OUTCOMES)
    want = {"hook_campaign_start.log": ["- campaign_start -"],
            "hook_campaign_end.log": ["- campaign_end -"]}
    for i, o in enumerate(OUTCOMES, 1):
        want[f"injections/{i:04d}/hook_injection_start.log"] = [f"{i} injection_start -"]
        want[f"injections/{i:04d}/hook_injection_end.log"] = [f"{i} injection_end {o}"]
    assert _native(out) == want
    assert [rows[i]["outcome"] for i in (1, 2, 3)] == OUTCOMES


def test_end_hook_failure_keeps_the_row(tmp_path, monkeypatch):
    """A failing injection_end marks only its row infrastructure_failure,
    with its target, bit and bytes; the later rows' hooks and campaign_end run."""
    ref, ref_rows, _ = _campaign(tmp_path / "ref", monkeypatch)
    out, rows, log = _campaign(tmp_path / "hk", monkeypatch, _hooks(fail_end=2))
    assert _events(out) == _expected(OUTCOMES)
    assert [rows[i]["outcome"] for i in (1, 2, 3)] == ["sdc", "infrastructure_failure", "masked"]
    keep = ("target_name", "bit_position", "original_value", "faulty_value")
    assert all(rows[i][k] == ref_rows[i][k] for i in (1, 2, 3) for k in keep)
    assert log.count("hook injection_end exited 1") == 1


def test_no_hooks_unchanged(tmp_path, monkeypatch):
    """No hooks: no hook file, the rows as before."""
    out, rows, log = _campaign(tmp_path, monkeypatch)
    assert _events(out) is None and _native(out) == {}
    assert [rows[i]["outcome"] for i in (1, 2, 3)] == OUTCOMES
    assert "hook " not in log


def test_lifecycle_off_and_staged_backend():
    """The replay rule: lifecycle_off (fleet dispatch) gives no hook and no
    coprocess; otherwise the hooks with no coprocess; a staged
    controller (gem5's loop) is not a replay backend and gets no manager."""
    from fim.campaigns import base_campaign as bc
    from fim.core.hook_view import hook_spec
    spec = hook_spec({"hooks": _hooks()["hooks"], "_coprocess_campaign": {"cmd": "x"},
                      "serial_feeder_cmd": "y"})
    off = bc._lifecycle_for_replay(spec, lifecycle_off=True)
    assert off.hooks == () and off.coprocess_campaign is None
    on = bc._lifecycle_for_replay(spec, lifecycle_off=False)
    assert on.hooks == spec.hooks and on.coprocess_campaign is None and on.feeder_cmd is None
    assert not bc._replay_backend(type("Staged", (), {"injection_loop": "staged"})())
    assert not bc._replay_backend(object())
    assert bc._replay_backend(type("Replay", (), {"injection_loop": "replay"})())


@pytest.mark.parametrize("scope", ["campaign", "injection", "with_hooks"])
def test_coprocess_never_started(tmp_path, monkeypatch, scope):
    """A coprocess on OVP is named in one warning and never started, in
    the golden or the campaign; with hooks, the hooks still run in QEMU's order."""
    mk = tmp_path / "markers"
    mk.mkdir()
    extra = _hooks() if scope == "with_hooks" else {}
    cmd = (f"touch {mk}/injection_{{injection_id}}" if scope == "injection"
           else f"touch {mk}/campaign; sleep 30")
    extra["coprocess"] = {"injection" if scope == "injection" else "campaign": cmd}
    out, rows, log = _campaign(tmp_path / "c", monkeypatch, extra)
    assert list(mk.iterdir()) == []
    assert log.count("IGNORED on the ovp backend") == 1
    assert [rows[i]["outcome"] for i in (1, 2, 3)] == OUTCOMES
    if scope == "with_hooks":
        assert _events(out) == _expected(OUTCOMES)
