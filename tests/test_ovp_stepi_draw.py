# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The seeded stepi draw on OVP, one hart, offline on the fake driver. The draw is HFIM's shared builder on
both backends: per row randint(min_instructions, max_instructions), the
register, the bit; OVP maps each N to the coordinate N - R + 1. Nothing here
runs the licensed simulator."""
import json

import pytest

from fim.campaigns.register_campaign import RegisterCampaign
from fim.core.ovp_plan import PlanRefused, check_config
from fim.utils.prng import SeededPRNG
from tests.ovp_support import install_package, ovp_config
from tests.test_ovp_random import (GOLDEN, RETIRED_EXIT, RETIRED_INIT, _qemu_draw, _random_repo,
                                   _rows, _run)

R = 6
DRAW = {"injection_mode": "stepi", "stepi_reset_steps": R, "seed": 7, "num_injections": 6,
        "target_registers": ["a0", "t6", "ra", "s1"]}


def _evidence(out):
    return {int(p.stem.split("_")[1]): json.loads(p.read_text())
            for p in sorted((out / "ovp_evidence").glob("injection_*.json"))}


def _ovp_run(tmp_path, monkeypatch, **cfg):
    install_package(tmp_path, monkeypatch, {"golden_count": RETIRED_EXIT, "init_count": RETIRED_INIT})
    root, elf, path = _random_repo(tmp_path, **dict(DRAW, **cfg))
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    r = _run(root, "fim.scripts.run_campaign", "campaigns/ovp.yaml")
    return root, elf, path, r


def _results(root):
    import csv
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    if not out:
        return None, []
    with open(out[0] / "injections.csv", newline="") as f:
        return out[0], list(csv.DictReader(f))


def _qemu(path, tmp_path, elf):
    """QEMU's draw of the same campaign: the same file without the OVP-only
    stepi_reset_steps, and goldens' totals unlike OVP's (999, 3): with the
    bounds stated they take no part in the draw."""
    import yaml
    data = yaml.safe_load(open(path))
    data.pop("stepi_reset_steps")
    q = tmp_path / "qemu-src.yaml"
    q.write_text(yaml.safe_dump(data))
    return _qemu_draw(RegisterCampaign, q, tmp_path, elf=str(elf),
                      total_instructions=999, fim_init_icount=3)


def test_seeded_stepi_window_rules():
    """A seeded stepi draw on OVP is accepted only with
    max_instructions stated and min_instructions (as QEMU reads it, default 0)
    at or after R, both integers; refused without the top, with a bool or
    float, with min < R (the default 0 included), with max < min, or with
    injection_icounts. min = max is refused, by OVP and by the rule every
    backend shares (max_instructions > min_instructions); [R, R + 1], the
    narrowest window at the origin, is accepted."""
    from fim.utils.config import ConfigValidationError, validate_config
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp())

    def cfg(**over):
        c = ovp_config(tmp, injection_mode="stepi", stepi_reset_steps=R, **over)
        c.pop("faultlist_csv")
        return {k: v for k, v in c.items() if v is not None}
    check_config(cfg(min_instructions=6, max_instructions=23))
    check_config(cfg(min_instructions=6, max_instructions=7))
    with pytest.raises(PlanRefused, match="max_instructions: 6 is not above min_instructions 6"):
        check_config(cfg(min_instructions=6, max_instructions=6))
    q = {k: v for k, v in cfg(min_instructions=6, max_instructions=6).items()
         if k not in ("simulator", "simulator_backend", "stepi_reset_steps", "hang_icount_factor")}
    q["target_registers"] = ["a0"]
    with pytest.raises(ConfigValidationError, match=r"max_instructions \(6\) must be greater"):
        validate_config(q)                                  # QEMU: the same, by the common rule
    for over, why in (({}, "draws only from a stated window"),
                      ({"min_instructions": 6}, "draws only from a stated window"),
                      ({"max_instructions": 23}, "min_instructions: 0 is inside"),
                      ({"min_instructions": True, "max_instructions": 23}, "draws only from a stated window"),
                      ({"min_instructions": 6, "max_instructions": 23.0}, "draws only from a stated window"),
                      ({"min_instructions": 5, "max_instructions": 23}, "min_instructions: 5 is inside"),
                      ({"min_instructions": 0, "max_instructions": 23}, "min_instructions: 0 is inside"),
                      ({"min_instructions": 9, "max_instructions": 8}, "is not above min_instructions 9"),
                      ({"min_instructions": 6, "max_instructions": 23, "injection_icounts": [7]},
                       "with injection_icounts is not supported")):
        with pytest.raises(PlanRefused, match=why):
            check_config(cfg(**over))


def test_seeded_stepi_draw_equals_qemu(tmp_path, monkeypatch):
    """Through the run path the Server uses, an OVP seeded stepi campaign
    draws the faultlist a QEMU stepi campaign of the same configuration and
    seed draws (N, register, bit per row), with the bounds as stated (inclusive)
    whatever the goldens' totals; each row is staged at coordinate N - R + 1.
    The QEMU draw consumes, per row, exactly randint(min, max), choice(registers),
    randint(0, 63), in that order."""
    root, elf, path, r = _ovp_run(tmp_path, monkeypatch, min_instructions=6, max_instructions=400)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out, rows = _results(root)
    got = _rows(rows)
    calls = []

    class Logged(SeededPRNG):
        def randint(self, a, b):
            v = super().randint(a, b)
            calls.append(("randint", a, b, v))
            return v

        def choice(self, seq):
            v = super().choice(seq)
            calls.append(("choice", tuple(seq), v))
            return v
    import tests.test_ovp_random as tr
    real = tr.SeededPRNG
    tr.SeededPRNG = Logged
    try:
        want = _qemu(path, tmp_path, elf)
    finally:
        tr.SeededPRNG = real
    assert got == want, (got, want)
    assert [c[0] for c in calls] == ["randint", "choice", "randint"] * 6
    assert all(c[1:3] == (6, 400) for c in calls[0::3]) and all(c[1:3] == (0, 63) for c in calls[2::3])
    ns = [int(x["instruction_count"]) for x in rows]
    assert ns == [c[3] for c in calls[0::3]] and all(6 <= n <= 400 for n in ns)
    ev = _evidence(out)
    assert [ev[i + 1]["requested"]["coordinate"] for i in range(6)] == [n - R + 1 for n in ns]


def test_seeded_stepi_window_at_the_origin(tmp_path, monkeypatch):
    """The narrowest window at the declared origin, [R, R + 1]: every row
    is N in {R, R + 1}, staged at coordinate N - R + 1 in {1, 2} (the ELF entry
    or one instruction after it), and equal to QEMU's draw."""
    root, elf, path, r = _ovp_run(tmp_path, monkeypatch, min_instructions=R, max_instructions=R + 1)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out, rows = _results(root)
    ns = [int(x["instruction_count"]) for x in rows]
    assert set(ns) <= {R, R + 1}
    assert [e["requested"]["coordinate"] for e in _evidence(out).values()] == [n - R + 1 for n in ns]
    assert _rows(rows) == _qemu(path, tmp_path, elf)


@pytest.mark.parametrize("hi, ok", [(GOLDEN + R - 1, True), (GOLDEN + R, False)])
def test_seeded_stepi_window_past_the_golden(tmp_path, monkeypatch, hi, ok):
    """max_instructions whose coordinate max - R + 1 is after the
    OVP golden's last coordinate (total_instructions) makes the window not
    representable: the campaign is refused before its first injection, whole,
    naming the bound; no row is trimmed or drawn again. The last representable
    top (coordinate = total) is accepted."""
    root, elf, path, r = _ovp_run(tmp_path, monkeypatch, min_instructions=R, max_instructions=hi)
    out, rows = _results(root)
    if ok:
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
        assert len(rows) == 6 and all(R <= int(x["instruction_count"]) <= hi for x in rows)
    else:
        assert r.returncode != 0
        assert f"max_instructions: {hi} is coordinate {GOLDEN + 1}" in r.stdout + r.stderr
        assert "nothing is trimmed or drawn again" in r.stdout + r.stderr
        assert not rows


def test_seeded_stepi_repeat_identical(tmp_path, monkeypatch):
    """The same campaign twice (the same seed and window) draws and stages
    the same rows."""
    a = _ovp_run(tmp_path / "a", monkeypatch, min_instructions=6, max_instructions=400)
    b = _ovp_run(tmp_path / "b", monkeypatch, min_instructions=6, max_instructions=400)
    assert a[3].returncode == 0 and b[3].returncode == 0
    (oa, ra), (ob, rb) = _results(a[0]), _results(b[0])
    assert _rows(ra) == _rows(rb)
    assert ([e["requested"]["coordinate"] for e in _evidence(oa).values()]
            == [e["requested"]["coordinate"] for e in _evidence(ob).values()])


@pytest.mark.parametrize("mode, extra, budget", [
    ("stepi", {"stepi_reset_steps": R, "min_instructions": R, "max_instructions": R + 1}, None),
    ("stepi", {"stepi_reset_steps": R, "min_instructions": R, "max_instructions": 22}, None),
    ("icount", {"max_instructions": 5000}, 5000),
    ("icount", {}, None),
    ("stepi-replay", {"stepi_reset_steps": R, "max_instructions": 5000}, 5000),
    ("stepi-replay", {"stepi_reset_steps": R}, None),
])
def test_draw_top_is_not_the_golden_budget(tmp_path, monkeypatch, mode, extra, budget):
    """In a seeded stepi draw, max_instructions is the draw's top,
    not a cap on the golden run: the golden is launched without --budget, so a
    [R, R + 1] window cannot stop a fresh golden before fim_exit; in every other
    mode, and in a stepi replay (faultlist_csv: nothing drawn), max_instructions
    stays the golden's budget, as before. The fake driver ignores --budget, so
    the argument the controller passes is what is checked."""
    from tests.ovp_support import new_controller
    from tests.test_ovp_stepi import ELF
    install_package(tmp_path, monkeypatch, {})
    cfg = ovp_config(tmp_path, elf=ELF, injection_mode=mode.split("-")[0],
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "obs", "type": "uint64_t[8]"}]},
                     **extra)
    cfg = {k: v for k, v in cfg.items() if v is not None}
    if mode == "stepi":
        cfg.pop("faultlist_csv", None)
    c = new_controller(cfg)
    seen = []
    real = c._argv

    def spy(console, b, *a, **k):
        seen.append(b)
        return real(console, b, *a, **k)
    c._argv = spy
    c.run_golden(str(ELF), 30)
    assert seen == [budget]
    argv = real("console.txt", seen[0])
    assert ("--budget" in argv) == (budget is not None)
