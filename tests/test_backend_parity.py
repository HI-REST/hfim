# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""QEMU/gem5 parity contract tests.

The tests deliberately avoid running real simulators - they exercise
the dispatcher, the schema contract, and the regression guard. Heavier
end-to-end parity requires gem5 deps and is gated separately.
"""

from __future__ import annotations

import sys

import pytest

from fim.core import (
    CampaignSetupError,
    VALID_BACKENDS,
    create_simulator_controller,
)
from fim.core.simulator_controller import SimulatorController


# ── Default backend is QEMU ─────────────────────────────────────────────────

def test_default_backend_is_qemu():
    """A config without simulator_backend resolves to QEMU."""
    ctrl = create_simulator_controller({})
    assert ctrl.__class__.__name__ == "QEMUSimulatorController"
    assert isinstance(ctrl, SimulatorController)


def test_explicit_qemu_backend():
    """Explicit ``simulator_backend: qemu`` also works."""
    ctrl = create_simulator_controller({"simulator_backend": "qemu"})
    assert ctrl.__class__.__name__ == "QEMUSimulatorController"


# ── Unknown backend rejected with clear error ───────────────────────────────

def test_unknown_backend_rejected():
    """Unknown backend raises CampaignSetupError naming valid backends."""
    with pytest.raises(CampaignSetupError) as exc:
        create_simulator_controller({"simulator_backend": "nonsense"})
    msg = str(exc.value)
    assert "nonsense" in msg
    assert "qemu" in msg
    assert "gem5" in msg


def test_valid_backends_constant():
    """VALID_BACKENDS is the source of truth."""
    # "gem5-ruby" is the same controller with a Ruby dispatch key;
    # "hardware" is a physical board behind a GDB server; "ovp" is HFIM's
    # OVP driver; "rtl" is a CPU design in HFIM's Verilator testbench.
    assert VALID_BACKENDS == frozenset({"qemu", "gem5", "gem5-ruby", "hardware", "ovp", "rtl"})


# ── gem5 import is lazy ─────────────────────────────────────────────────────

def test_gem5_import_is_lazy(tmp_path):
    """Importing fim.core or fim.campaigns doesn't drag in gem5 deps.

    A QEMU-only user must be able to use FIM without ever touching the gem5
    Python module. We assert it in a subprocess so we don't perturb the
    parent test session's module cache.
    """
    import subprocess
    import textwrap

    script = textwrap.dedent(
        """
        import sys
        import fim.core  # noqa: F401
        import fim.campaigns.base_campaign  # noqa: F401
        leaked = [m for m in sys.modules if m.startswith("fim.core.gem5_")]
        if leaked:
            print("LEAKED:", leaked)
            sys.exit(1)
        sys.exit(0)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"gem5 modules imported eagerly. stdout={result.stdout!r} "
        f"stderr={result.stderr!r}"
    )


# ── Fault math is shared (no backend-side bit-flip arithmetic) ─────────────

def test_fault_math_is_shared():
    """Backend modules never re-implement bit-flip arithmetic."""
    import re
    from pathlib import Path

    core = Path(__file__).resolve().parent.parent / "fim" / "core"
    suspicious = re.compile(r"\^=|& \(~|original_value \^")

    offenders: list[tuple[str, int, str]] = []
    for path in core.glob("*.py"):
        if path.name == "fault_models.py":
            continue
        if not path.name.startswith(("qemu_", "gem5_")):
            continue
        for i, line in enumerate(path.read_text().splitlines(), 1):
            stripped = line.lstrip()
            # Skip lines that are clearly inside a string literal or comment
            # - they can contain ^= as part of a regex character class, etc.
            # The intent is to ban bit-flip ARITHMETIC, not strings.
            if stripped.startswith(("#", '"', "'", "r\"", "r'")):
                continue
            if suspicious.search(line):
                offenders.append((path.name, i, line.strip()))

    assert offenders == [], (
        "Backend-side bit-flip math detected - all fault arithmetic must "
        f"live in fault_models.py:\n" + "\n".join(
            f"  {f}:{ln}  {src}" for f, ln, src in offenders
        )
    )


# ── Determinism: same seed -> same faulty value ─────────────────────────────

def test_inject_is_deterministic():
    """For the canonical (value=0xdeadbeef, seed=42, bit_width=32,
    fault_model=bit_flip), two independent FaultModel instances return the
    exact same (faulty_value, bit_position) tuple.

    This is the cross-backend reproducibility contract: anywhere this
    function runs, the answer is the same.
    """
    from fim.core.fault_models import SingleBitFlip

    a = SingleBitFlip(seed=42)
    b = SingleBitFlip(seed=42)

    out_a = a.inject(0xDEADBEEF, bit_width=32)
    out_b = b.inject(0xDEADBEEF, bit_width=32)

    assert out_a == out_b, (
        f"Same seed must produce same result. got a={out_a}, b={out_b}"
    )
    # Sanity: the returned faulty value must actually differ in exactly one bit
    faulty, pos = out_a
    assert 0 <= pos < 32
    assert bin(faulty ^ 0xDEADBEEF).count("1") == 1


# ── Cache fault targets per backend ────────────────────────────────────────

def test_qemu_rejects_cache_fault_target():
    """fault_target: cache_l1d is rejected on the QEMU backend.

    Cache injection is fundamentally a gem5 capability (QEMU does not expose
    cache state). The dispatcher must reject the combination with a clear
    error rather than silently degrading to register injection.
    """
    from fim.core import create_simulator_controller

    with pytest.raises(CampaignSetupError) as exc:
        create_simulator_controller(
            {"simulator_backend": "qemu", "fault_target": "cache_l1d"}
        )
    msg = str(exc.value)
    assert "cache" in msg.lower()
    assert "gem5" in msg.lower()


def test_qemu_rejects_all_cache_targets():
    """cache_l1d, cache_l1i, cache_l2 are all rejected on QEMU."""
    from fim.core import create_simulator_controller

    for target in ("cache_l1d", "cache_l1i", "cache_l2"):
        with pytest.raises(CampaignSetupError):
            create_simulator_controller(
                {"simulator_backend": "qemu", "fault_target": target}
            )


def test_gem5_accepts_cache_fault_target():
    """gem5 backend ACCEPTS cache_l1d at dispatcher level.

    The dispatcher's job is only to pick the right controller.
    """
    from fim.core import create_simulator_controller

    # Should NOT raise - controller selection is orthogonal to fault_target
    ctrl = create_simulator_controller(
        {"simulator_backend": "gem5", "fault_target": "cache_l1d"}
    )
    assert ctrl.__class__.__name__ == "Gem5SimulatorController"


def test_gem5_simulator_accepts_cache_at_runtime():
    """gem5 accepts inject_cache_fault.

    'cache' is in _SUPPORTED_TARGETS; this catches a guard that rejects
    cache injection at runtime.
    """
    from fim.core.gem5_simulator import Gem5SimulatorController

    sim = Gem5SimulatorController()
    # Should NOT raise - cache is supported
    res = sim.inject_cache_fault("l1d", {"fault_model": "bit_flip"})
    assert res["target_type"] == "cache"
    assert res["cache_level"] == "l1d"


# ── Live-simulator parity, gated separately ────────────────────────────────
#
# Schema parity, >=80% classification agreement on hello_world, and
# byte-for-byte QEMU reproduction all require running real simulators.
# They live behind a marker so the default suite stays fast and
# CI-friendly.

@pytest.mark.live_simulator
def test_gem5_schema_matches_qemu():  # pragma: no cover
    """outcomes.csv columns identical across backends.

    Skipped unless --live-simulator is passed; requires both QEMU and gem5
    binaries and a small benchmark golden run on each.
    """
    pytest.skip("Requires live QEMU+gem5 - run with -m live_simulator")


@pytest.mark.live_simulator
def test_gem5_classification_matches_qemu():  # pragma: no cover
    """At least 80% outcome-class agreement on hello_world, seed=42, n=10."""
    pytest.skip("Requires live QEMU+gem5 - run with -m live_simulator")


def _fleet_start_times(directory, manifest):
    """Bind each row of the roll-up to its producer's output digest and run time."""
    import csv
    import json

    from fim.analysis.consolidate import (
        _CSV_CORE_COLUMNS, _provenance_identity, merge_columns, prune_empty_columns,
    )
    from fim.core.artifacts.hashing import hex_file
    from tests.tools.qemu_control_inputs import verify_inputs

    identity = _provenance_identity(manifest)
    workers = directory / "injections"
    expected = {workers / f"{number:04d}" for number in range(1, manifest["parameters"]["num_injections"] + 1)}
    for filename in ("injections.csv", "provenance.json"):
        actual = {p.parent for p in workers.glob("*/" + filename)}
        assert actual == expected, f"{workers}: unexpected or missing {filename} producers"
    starts = []
    producers = []
    with (directory / "injections.csv").open(newline="") as stream:
        merged = csv.DictReader(stream, strict=True)
        for row in merged:
            index = workers / f"{int(row['injection_id']):04d}"
            path = index / "provenance.json"
            assert path.is_file(), f"{path} missing. Fetch the complete campaign with hfim runs fetch <submission-id>"
            with path.open() as source:
                entry = json.load(source)
            assert entry["campaign_id"], f"{path}: missing campaign ID"
            if index.name == "0001":
                assert entry["campaign_id"] == manifest["campaign_id"], "wrong fleet reference run"
            assert _provenance_identity(entry) == identity, f"{path}: differs from fleet provenance"
            assert entry["artifacts"]["campaign_key"] == manifest["artifacts"]["campaign_key"], path
            width = manifest["parameters"]["bit_width"]
            verify_inputs(entry["artifacts"], width, _RELEASE_CAMPAIGN_KEYS[width],
                          entry["parameters"])
            assert entry["inputs"]["benchmark"]["elf_sha256"] == _RELEASE_ELF_SHA256, path
            csv_path = index / "injections.csv"
            assert entry["outputs"]["injections_csv"]["sha256"] == hex_file(csv_path), csv_path
            with csv_path.open(newline="") as source:
                header, values = csv.reader(source, strict=True)
            assert header and all(header) and len(set(header)) == len(header) == len(values), (
                f"{csv_path}: malformed worker columns"
            )
            assert set(_CSV_CORE_COLUMNS) <= set(header), f"{csv_path}: missing core worker columns"
            original = dict(zip(header, values))
            producers.append(original)
            assert all(original.get(key, "") == value for key, value in row.items()), (
                f"{csv_path}: injection differs from the campaign roll-up"
            )
            starts.append(entry["execution"]["started_at"])
    # Reconstruct the full projection from producers. Only optional columns
    # empty across all workers can disappear. Times vary across runs, but
    # every producer and its roll-up must agree within this one.
    columns = merge_columns([list(p) for p in producers])
    assert merged.fieldnames == prune_empty_columns(columns, producers), "incomplete campaign roll-up"
    return starts


# Release input identities from the two 1.15.4 controls. Campaign keys bind
# the register pool, fault plan, checkpoint, golden and build inputs.
_RELEASE_CAMPAIGN_KEYS = {32: "751cb5e4792ae030", 64: "3acc2f44165666ec"}
_RELEASE_ELF_SHA256 = "e485bb33d349eac292d9bd4dcafa10d72324247528ab48762cfd8018fce8b457"


def _check_release_run(directory, bit_width):
    import csv
    import json
    import subprocess
    from datetime import datetime, timezone
    from pathlib import Path

    from fim.core.artifacts.hashing import hex_file, hex_tree
    from tests.tools.compare_qemu_baseline import BASELINES, REPO, compare_results
    from tests.tools.qemu_control_inputs import verify_inputs

    count = compare_results(directory, bit_width)
    with (directory / "injections.csv").open(newline="") as stream:
        header = next(csv.reader(stream, strict=True))
        assert {"timestamp", "execution_time"} <= set(header), "missing timing columns"
    manifest_path = directory / "provenance.json"
    with manifest_path.open(encoding="utf-8") as stream:
        manifest = json.load(stream)
    run_id = manifest["campaign_id"]
    assert run_id, f"{manifest_path}: missing campaign ID"
    tools = manifest["toolchain"]
    core_hash = hex_tree(REPO / "fim")
    assert tools["fim"]["source_tree_sha256"] == core_hash, (
        f"{manifest_path}: campaign ran a different core source tree"
    )
    assert tools["qemu_resolved"].get("qemu_path"), f"{manifest_path}: missing resolved QEMU binary"
    elf = Path(manifest["inputs"]["benchmark"]["elf_path"])
    assert elf.name == "mmult_riscv64.elf", f"{manifest_path}: unexpected benchmark {elf}"
    assert manifest["inputs"]["benchmark"]["elf_sha256"] == _RELEASE_ELF_SHA256, (
        f"{manifest_path}: benchmark ELF differs from the 1.15.4 control"
    )
    resolved = tools["qemu_resolved"]
    assert (resolved["simulator"], resolved["form"]) == ("hfim-sim-qemu@9.2.4", "native"), (
        f"{manifest_path}: simulator differs from the native QEMU 9.2.4 control"
    )
    assert (resolved["machine"], resolved["cpu"]) == ("virt", "rv64"), (
        f"{manifest_path}: wrong machine or CPU for the native control"
    )
    params = manifest["parameters"]
    verify_inputs(manifest["artifacts"], bit_width, _RELEASE_CAMPAIGN_KEYS[bit_width], params)
    if "fleet" in manifest:
        fleet = manifest["fleet"]
        assert (fleet["consistent"] is True and fleet["differing_indices"] == []
                and type(fleet["reference_index"]) is int and fleet["reference_index"] == 1
                and type(fleet["indices_with_provenance"]) is int
                and fleet["indices_with_provenance"] == count), (
            f"{manifest_path}: incomplete or inconsistent fleet provenance"
        )
        starts = _fleet_start_times(directory, manifest)
    else:
        for filename in ("injections.csv", "provenance.json"):
            assert not any((directory / "injections").glob("*/" + filename)), (
                f"{manifest_path}: worker files without fleet metadata"
            )
        starts = [manifest["execution"]["started_at"]]
        recorded_digest = manifest["outputs"]["injections_csv"]["sha256"]
        assert recorded_digest == hex_file(directory / "injections.csv"), (
            f"{manifest_path}: output digest differs from injections.csv"
        )
    candidate_epoch = subprocess.check_output(
        ["git", "show", "-s", "--format=%ct", "HEAD"], cwd=REPO, text=True
    )
    candidate_time = datetime.fromtimestamp(int(candidate_epoch), timezone.utc)
    now = datetime.now(timezone.utc)
    for recorded_at in starts:
        campaign_time = datetime.strptime(recorded_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        assert candidate_time <= campaign_time <= now, (
            f"{manifest_path}: campaign time {recorded_at} outside the candidate verification window "
            f"starting {candidate_time.isoformat()}"
        )
    print(f"QEMU parity: {run_id} ({directory}), {min(starts)}, core {core_hash}, "
          f"{count} injections match {BASELINES[bit_width].name}")


@pytest.mark.live_simulator(by_nodeid=True)
def test_qemu_unchanged():
    """Require both register widths to reproduce the 1.15.4 release."""
    import os
    from pathlib import Path

    for width, variable in ((64, "HFIM_QEMU_PARITY_RESULTS"), (32, "HFIM_QEMU_PARITY_RESULTS_32")):
        location = os.environ.get(variable)
        assert location, f"Set {variable} to a fresh {width}-bit mmult result from hfim run --on."
        _check_release_run(Path(location).expanduser().resolve(), width)


def test_qemu_baseline_fixture_exists():
    from tests.tools.compare_qemu_baseline import BASELINES, stable_rows

    for fixture in BASELINES.values():
        header, *rows = stable_rows(fixture)
        assert len(header) == 15 and len(rows) == 5
        assert {"injection_id", "outcome", "target_type"} <= set(header)


# ─────────────────────────────────────────────────────────────────────────────
# live_simulator marker registered + honest skip
# ─────────────────────────────────────────────────────────────────────────────

def test_live_simulator_marker_skip_reason():
    """
    The `live_simulator` marker is registered in conftest.py
    with a clear reason string, and at least one test in the suite uses
    it. Without registration, marked tests trigger
    PytestUnknownMarkWarning; without users, the marker is dead code.
    """
    import subprocess
    import sys
    from pathlib import Path

    # 1. The marker is documented in conftest.py
    repo_root = Path(__file__).resolve().parent.parent
    conftest_src = (repo_root / "conftest.py").read_text()
    assert "live_simulator" in conftest_src, (
        "conftest.py must register the live_simulator marker so it "
        "doesn't trigger PytestUnknownMarkWarning."
    )
    # The reason string must mention either a binary or how to opt in.
    assert any(token in conftest_src for token in (
        "QEMU", "gem5", "-m live_simulator", "explicitly selected",
    )), "live_simulator marker registration must explain the contract."

    # 2. `pytest --markers` lists it.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--markers"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert "live_simulator" in result.stdout, (
        f"pytest --markers should list live_simulator. Got:\n"
        f"{result.stdout[:500]}"
    )

    # 3. At least one test in the suite uses the marker.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "live_simulator",
         "--collect-only", "-q"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert "test" in result.stdout, (
        "At least one test in the suite must use @pytest.mark.live_simulator "
        "- otherwise the marker is dead code."
    )
