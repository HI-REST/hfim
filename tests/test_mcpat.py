# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""McPAT post-processing contract tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


def test_translator_invokable():
    """scripts/gem5_to_mcpat.py exists and runs --help cleanly."""
    import subprocess
    script = Path(__file__).resolve().parent.parent / "scripts" / "gem5_to_mcpat.py"
    assert script.exists(), f"missing {script}"
    r = subprocess.run(
        ["python3", str(script), "--help"], capture_output=True, text=True
    )
    assert r.returncode == 0, f"--help failed: {r.stderr}"
    # Verify the documented flag surface
    for flag in ("--config", "--stats", "--template", "--output"):
        assert flag in r.stdout, f"missing flag {flag} in --help output"


def test_riscv_template_exists():
    """fim/configs/mcpat/c906.xml exists with template placeholders.

    This check only ensures the file exists and references the
    templating syntax; it does not check the architectural parameters.
    """
    tpl = Path(__file__).resolve().parent.parent / "fim" / "configs" / "mcpat" / "c906.xml"
    assert tpl.exists()
    txt = tpl.read_text()
    assert "config.system" in txt or "stats.system" in txt
    assert "C906" in txt or "RV64" in txt, "Template must declare board lineage"


def test_pi5_profile_renders_four_independent_cores_and_private_caches(tmp_path):
    """The Pi 5 profile binds measured activity to each core and its L2."""
    import json
    import subprocess
    import sys
    from xml.etree import ElementTree

    root = Path(__file__).resolve().parents[1]
    cpus, stats = [], ["simFreq 1000000000000", "simTicks 417000"]
    clock = {"path": "system.clk_domain", "clock": [417]}
    for i in range(4):
        path = f"system.cpu{i}"
        cpu = {"path": path, "type": "BaseO3CPU", "clk_domain": clock["path"], "isa": [{"type": "ArmISA"}]}
        stats.extend([f"{path}.numCycles 1000", f"{path}.committedInsts {100+i}",
                      f"{path}.numInsts {110+i}"])
        for key in ("icache", "dcache", "l2cache"):
            cpu[key] = {"path": f"{path}.{key}", "size": 524288 if key == "l2cache" else 65536,
                        "assoc": 8 if key == "l2cache" else 4}
            if i == 0 and key == "dcache":
                stats.append(f"{path}.dcache.blockedCycles::no_mshrs 0")
            else:
                stats.append(f"{path}.{key}.overallAccesses::total {10+i}")
        cpus.append(cpu)
    cfg, counters, output = [tmp_path / n for n in ("config.json", "stats.txt", "mcpat.xml")]
    cfg.write_text(json.dumps({"system": {"cpu": cpus, "clk_domain": clock}}))
    counters.write_text("\n".join(stats))
    cmd = [sys.executable, str(root / "scripts/gem5_to_mcpat.py"), "-c", str(cfg),
           "-s", str(counters), "-t", str(root / "fim/configs/mcpat/raspberry_pi_5.xml"),
           "-o", str(output)]
    subprocess.run(cmd, check=True)
    system = ElementTree.parse(output).getroot().find("component")
    assert system.find("stat[@name='total_cycles']").get("value") == "1000.0"
    cores = system.findall("component[@type='Core']")
    caches = system.findall("component[@type='CacheUnit']")
    assert len(cores) == len(caches) == 4
    for i, (core, cache) in enumerate(zip(cores, caches)):
        assert core.get("id") == f"system.core{i}"
        assert float(core.find("stat[@name='committed_instructions']").get("value")) == 100+i
        assert cache.get("id") == f"system.L2{i}"
        assert float(cache.find("stat[@name='read_accesses']").get("value")) == 10+i
    idle = cores[0].find("component[@name='Data Cache']/stat[@name='read_accesses']")
    assert float(idle.get("value")) == 0
    assert all(float(v.get("value")) >= 0 for v in system.iter("stat"))
    cfg.write_text(json.dumps({"system": {"cpu": cpus[:1]}}))
    refused = subprocess.run(cmd, capture_output=True, text=True)
    assert refused.returncode and "requires four" in refused.stderr


def test_csv_has_power_columns():
    """to_dict() contains power and area columns."""
    from fim.campaigns.base_campaign import InjectionResult
    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    cols = set(res.to_dict().keys())
    needed = {"core_power_W", "l1d_power_W", "l2_power_W", "total_power_W", "total_area_mm2"}
    assert needed <= cols, f"missing power cols: {needed - cols}"


def test_qemu_csv_has_power_columns():
    """QEMU CSV also has power columns (empty)."""
    from fim.campaigns.base_campaign import InjectionResult
    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    d = res.to_dict()
    for col in ("core_power_W", "l1d_power_W", "l2_power_W", "total_power_W", "total_area_mm2"):
        assert col in d
        assert d[col] == ""


def test_translator_produces_nonempty_xml(tmp_path):
    """Translator produces non-empty mcpat-in.xml.

    The translator handles (a) clock-list eval, (b) cpu-as-singleton-list
    traversal, (c) None mid-path objects, (d) unresolvable param exprs with
    soft fallbacks, so the XML lands non-empty even when individual params
    can't be resolved (logged as warnings).
    """
    import subprocess
    script = Path(__file__).resolve().parent.parent / "scripts" / "gem5_to_mcpat.py"
    fixture = Path(__file__).resolve().parent / "fixtures" / "gem5_sample_m5out"
    out = tmp_path / "mcpat-in.xml"
    r = subprocess.run(
        ["python3", str(script),
         "-c", str(fixture / "config.json"),
         "-s", str(fixture / "stats.txt"),
         "-t", "fim/configs/mcpat/template.xml",
         "-o", str(out)],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    assert out.exists() and out.stat().st_size > 0, "mcpat-in.xml must be non-empty"


def _latest_mcpat_campaign():
    """Most recent campaign whose injection_0001/ contains a
    mcpat-in.xml (or any McPAT-derived power_W signal in injections.csv).
    """
    import csv
    base = _campaign_results()
    if base is None or not base.exists():
        return None
    for c in sorted(base.glob("*_riscv64_*"), reverse=True):
        try:
            rows = list(csv.DictReader(open(c / "injections.csv")))
        except (OSError, csv.Error):
            continue
        for r in rows:
            for k in ("total_power_W", "core_power_W", "l1d_power_W"):
                v = r.get(k)
                if v and v not in ("", "0", "0.0"):
                    return c
        # Fallback: a mcpat-in.xml in the m5out dir is evidence McPAT ran
        if (c / "injection_0001" / "mcpat-in.xml").exists():
            return c
    return None


@pytest.mark.live_simulator
def test_power_columns_populated_in_live_campaign():
    """gem5 + McPAT campaign populates at least one power_W column in
    injections.csv. Verifies the producer wiring, not just the dataclass
    dict shape (which test_csv_has_power_columns already covers).
    """
    import csv
    camp = _latest_mcpat_campaign()
    if camp is None:
        pytest.skip(
            "No McPAT campaign yet: "
            + campaign_recipe("fibonacci", "mcpat_riscv64", simulator_backend="gem5",
                              mcpat=True, mcpat_template="fim/configs/mcpat/c906.xml",
                              num_injections=3, seed=7)
        )
    rows = list(csv.DictReader(open(camp / "injections.csv")))
    populated_rows = [
        r for r in rows
        if any(
            (r.get(k) or "") not in ("", "0", "0.0")
            for k in ("total_power_W", "core_power_W", "l1d_power_W")
        )
    ]
    assert populated_rows, (
        f"{camp.name}/injections.csv has no rows with any non-zero "
        f"power_W column. Producer wired but McPAT output not parsed."
    )


@pytest.mark.live_simulator
def test_mcpat_output_parse():
    """McPAT binary parses an input XML and emits a Total Runtime
    Energy line with a positive value.

    Uses the modernized regression-test XML bundled with the
    nv-gem5/ext/mcpat fork so the test exercises the binary itself,
    not the c906.xml template.
    """
    import shutil
    import subprocess

    import shlex

    host = os.environ.get("FIM_MCPAT_HOST")
    if not host:
        pytest.skip("set FIM_MCPAT_HOST to select a live McPAT host")
    mcpat = os.environ.get("FIM_MCPAT_BIN")
    sample = os.environ.get("FIM_MCPAT_SAMPLE")
    assert mcpat and sample, "set FIM_MCPAT_BIN and FIM_MCPAT_SAMPLE to remote paths"
    assert shutil.which("ssh"), "the live McPAT check requires ssh"
    cmd = ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]
    if key := os.environ.get("FIM_SSH_KEY"):
        cmd.extend(["-i", os.path.expanduser(key)])
    cmd.extend(["--", host, shlex.join(["timeout", "180", mcpat, "-infile", sample, "-print_level", "0"])])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
    except subprocess.TimeoutExpired:
        pytest.fail("mcpat timed out (>240 s)")
    # Distinguish "server unreachable" from "server up but mcpat broken".
    # SSH returns 255 with stderr starting with "ssh:" when it can't
    # establish the connection. That's an infrastructure state we can't
    # validate from this host - skip with a recipe instead of failing.
    if r.returncode == 255 and r.stderr.startswith("ssh:"):
        pytest.skip(
            f"server {host} unreachable ({r.stderr.strip()[:120]}). "
            "Re-run when the FIM server is back online."
        )
    assert r.returncode == 0, (
        f"mcpat exit={r.returncode}\nstdout tail:\n{r.stdout[-2000:]}\n"
        f"stderr tail:\n{r.stderr[-500:]}"
    )
    # Parse "Total Runtime Energy = NNN J" from the output. Any
    # positive value is acceptable.
    import re
    m = re.search(r"Total Runtime Energy\s*=\s*([\d.eE+-]+)\s*J", r.stdout)
    assert m is not None, (
        "mcpat output missing 'Total Runtime Energy = X J'. "
        f"Tail: {r.stdout[-500:]}"
    )
    value = float(m.group(1))
    assert value > 0, (
        f"mcpat Total Runtime Energy = {value} J (expected > 0). "
        "The sample template should produce non-zero runtime energy."
    )


@pytest.mark.live_simulator
def test_live_power_populated():
    """End-to-end gem5 + McPAT campaign populates total_power_W
    (preferred) or core_power_W with a positive float in injections.csv.
    """
    import csv
    camp = _latest_mcpat_campaign()
    if camp is None:
        pytest.skip(
            "No McPAT campaign yet (see test_power_columns_populated_"
            "in_live_campaign for the command)."
        )
    rows = list(csv.DictReader(open(camp / "injections.csv")))
    values = []
    for r in rows:
        for k in ("total_power_W", "core_power_W"):
            v = r.get(k) or ""
            if v:
                try:
                    values.append(float(v))
                except ValueError:
                    pass
    assert values, (
        f"{camp.name}: no parseable total_power_W or core_power_W "
        f"values in any row."
    )
    assert max(values) > 0, (
        f"{camp.name}: all power values are <= 0. "
        f"McPAT pipeline ran but produced no power signal."
    )


def test_c906_cacheunits_have_modern_schema():
    """Each CacheUnit component in c906.xml declares the flat modern
    McPAT params (level, size, block_size, assoc), not the older
    icache_config / dcache_config blob format.
    """
    xml = (
        Path(__file__).resolve().parent.parent
        / "fim" / "configs" / "mcpat" / "c906.xml"
    ).read_text()
    # Walk each CacheUnit component and check the 4 flat params live
    # inside its tag span (between <component ...type="CacheUnit"...>
    # and the next </component>).
    import re
    cache_ids = re.findall(
        r'id="([^"]+)"[^>]*type="CacheUnit"', xml
    )
    assert cache_ids, "no CacheUnit components found in c906.xml"
    # Split file into per-component blocks by component-start markers.
    blocks = {}
    for cid in cache_ids:
        m = re.search(
            rf'id="{re.escape(cid)}"[^>]*type="CacheUnit".*?</component>',
            xml, re.DOTALL,
        )
        if m:
            blocks[cid] = m.group(0)
    required = ("level", "size", "block_size", "assoc")
    legacy = ("icache_config", "dcache_config", "L2_config", "L3_config")
    failures = []
    for cid, blk in blocks.items():
        for req in required:
            if f'name="{req}"' not in blk:
                failures.append(f"{cid} missing flat param '{req}'")
        for old in legacy:
            if f'name="{old}"' in blk:
                failures.append(f"{cid} still uses the older '{old}' blob")
    assert not failures, "c906.xml CacheUnit schema gaps:\n  " + "\n  ".join(failures)


def test_c906_template_has_modern_types():
    """fim/configs/mcpat/c906.xml declares type= attributes on each
    component so modernized McPAT dispatch finds them. The reference
    nv-gem5/ext/mcpat/regression/test-0/power_region0.xml uses
    type=System / type=Core / type=CacheUnit / type=InstructionTLB /
    type=DataTLB / type=BranchPredictor on its components.
    """
    xml = (
        Path(__file__).resolve().parent.parent
        / "fim" / "configs" / "mcpat" / "c906.xml"
    ).read_text()
    expected = [
        ('id="system"',            'type="System"'),
        ('id="system.core0"',      'type="Core"'),
        ('id="system.core0.icache"', 'type="CacheUnit"'),
        ('id="system.core0.dcache"', 'type="CacheUnit"'),
        ('id="system.core0.itlb"',   'type="InstructionTLB"'),
        ('id="system.core0.dtlb"',   'type="DataTLB"'),
        ('id="system.core0.predictor"', 'type="BranchPredictor"'),
    ]
    missing = []
    for id_attr, type_attr in expected:
        # The id and type must appear on the same component element.
        # Loose match: find every line containing id_attr and assert the
        # corresponding type_attr is present somewhere on that line.
        ok = any(
            id_attr in line and type_attr in line
            for line in xml.splitlines()
        )
        if not ok:
            missing.append(f"{id_attr} missing {type_attr}")
    assert not missing, "c906.xml schema gaps:\n  " + "\n  ".join(missing)
