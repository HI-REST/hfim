# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Injection-window offline tests.

Asserts the fim_init..fim_exit injection window fix and the auto
hit-instance (GDB ignore-count) spread that lets breakpoint-mode
injections land across a loop's iterations rather than always firing on
the first hit of a PC.

- random window is bounded by fim_exit (with a .text-end fallback).
- per-spec random hit-instance K in [0, window_hit_count); FaultSpec +
  faultlist CSV column; deterministic with a seed; CSV round-trips it.
- missing window_hit_count degrades K to 0 (first hit).
- faultlist byte-identical for the same seed (the determinism guard).

These are unit-level: they drive the resolver and faultlist generator
directly with a fake ELF parser + the real seeded PRNG. No simulator,
no GDB, no network.
"""

import csv
from collections import Counter
from typing import Tuple

import pytest

from fim.campaigns.base_campaign import BaseCampaign, FaultSpec
from fim.utils.prng import SeededPRNG


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

class _FakeELF:
    """Minimal ELFParser stand-in: a symbol table + one .text section.

    raise_on records symbol names that should raise (to exercise the
    fim_exit-missing fallback path).
    """

    def __init__(self, symbols, text_start, text_size, raise_on=()):
        self._symbols = symbols
        self._text = (text_start, text_size)
        self._raise_on = set(raise_on)

    def get_symbol_address(self, name):
        if name in self._raise_on or name not in self._symbols:
            raise KeyError(f"symbol not found: {name}")
        return self._symbols[name]

    def get_section_info(self, name):
        if name != ".text":
            raise KeyError(name)
        return self._text


def _write_config(tmp_path, extra=""):
    cfg = f"""
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
min_instructions: 100
max_instructions: 10000
output_dir: "{tmp_path / 'results'}"
{extra}
"""
    p = tmp_path / "config.yaml"
    p.write_text(cfg)
    return str(p)


@pytest.fixture
def campaign_factory(tmp_path):
    """Build a concrete BaseCampaign with a fake ELF + seeded PRNG attached,
    bypassing setup() (no simulator needed for resolver/faultlist unit tests).
    """
    class _Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0x1234, 0x1235, bit_position or 0)

        def _select_injection_target(self) -> Tuple[str, str]:
            return ("register", "x10")

    def _make(extra="", elf=None, window_hit_count=0, seed=42, window_hits=None):
        cfg_path = _write_config(tmp_path, extra=extra)
        c = _Campaign(cfg_path)
        c.prng = SeededPRNG(seed=seed)
        c.elf_parser = elf
        # Per-PC histogram: tests that pass a scalar window_hit_count get a
        # flat histogram covering the whole [fim_init, fim_exit] window so any
        # drawn PC resolves to that trip count. Tests can override with an
        # explicit window_hits dict.
        if window_hits is not None:
            c.window_hits = dict(window_hits)
        elif window_hit_count > 0:
            c.window_hits = {
                pc: window_hit_count
                for pc in range(_SYMS["fim_init"], _SYMS["fim_exit"] + 1)
            }
        else:
            c.window_hits = {}
        c.window_hit_count = (
            max(c.window_hits.values()) if c.window_hits else 0
        )
        return c

    return _make


# fim_init at 0x1000, fim_exit at 0x1100 (256-byte window), but .text runs
# all the way to 0x8000 -- the buggy path used .text-end, the fix uses fim_exit.
_SYMS = {"fim_init": 0x1000, "fim_exit": 0x1100}
_TEXT_START = 0x1000
_TEXT_SIZE = 0x7000  # .text end = 0x8000, far past fim_exit


# ---------------------------------------------------------------------------
# Window bounded by fim_exit (+ fallback to .text end)
# ---------------------------------------------------------------------------

def test_window_end_is_fim_exit(campaign_factory):
    """Random breakpoint address must fall in [fim_init, fim_exit), NOT
    [fim_init, .text-end]. Draw many; every one stays under fim_exit."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    c = campaign_factory(extra="injection_mode: breakpoint", elf=elf)
    for _ in range(200):
        addr = c._select_injection_address()
        assert _SYMS["fim_init"] <= addr < _SYMS["fim_exit"], (
            f"address 0x{addr:x} escaped the fim_init..fim_exit window"
        )


def test_every_address_of_the_window_weighs_the_same(campaign_factory):
    """A 10-byte window has five 2-byte slots. The end is not one of them:
    it is fim_exit's entry, and was drawn half as often as the others."""
    elf = _FakeELF({"fim_init": 0x1000, "fim_exit": 0x100A}, _TEXT_START, _TEXT_SIZE)
    c = campaign_factory(extra="injection_mode: breakpoint", elf=elf)
    drawn = Counter(c._select_injection_address() for _ in range(5000))
    assert sorted(drawn) == [0x1000, 0x1002, 0x1004, 0x1006, 0x1008]
    assert min(drawn.values()) > 850 and max(drawn.values()) < 1150


def test_window_end_falls_back_to_text_end(campaign_factory):
    """When fim_exit is absent, the resolver falls back to the .text end so
    an un-instrumented benchmark still runs (with a warning)."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE, raise_on=("fim_exit",))
    c = campaign_factory(extra="injection_mode: breakpoint", elf=elf)
    text_end = _TEXT_START + _TEXT_SIZE
    saw_above_fim_exit = False
    for _ in range(200):
        addr = c._select_injection_address()
        assert _SYMS["fim_init"] <= addr < text_end
        if addr > _SYMS["fim_exit"]:
            saw_above_fim_exit = True
    # The whole point of the fallback: the window is wider than fim_exit.
    assert saw_above_fim_exit, "fallback window never exceeded fim_exit"


# ---------------------------------------------------------------------------
# Hit-instance generated, in range, deterministic, CSV round-trip
# ---------------------------------------------------------------------------

def test_hit_instance_in_range(campaign_factory):
    """Breakpoint mode + a known window_hit_count -> every faultlist spec
    carries a hit_instance in [0, window_hit_count)."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    hits = 50
    c = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf, window_hit_count=hits
    )
    faultlist = c._generate_faultlist()
    assert len(faultlist) == 5
    seen = set()
    for fs in faultlist:
        assert 0 <= fs.hit_instance < hits
        seen.add(fs.hit_instance)
    # With 5 draws over a 50-wide range, expect spread (not all identical).
    assert len(seen) > 1, "hit_instance never varied -- no iteration spread"


def test_hit_instance_deterministic_with_seed(campaign_factory):
    """Same seed + same window_hit_count -> identical hit_instance sequence."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    a = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf, window_hit_count=50, seed=7
    )._generate_faultlist()
    elf2 = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    b = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf2, window_hit_count=50, seed=7
    )._generate_faultlist()
    assert [fs.hit_instance for fs in a] == [fs.hit_instance for fs in b]


def test_faultlist_csv_roundtrips_hit_instance(tmp_path):
    """A FaultSpec with hit_instance -> CSV row -> FaultSpec preserves K."""
    original = FaultSpec(
        0, 0x1234, "register", "x10", bit_position=6, hit_instance=17
    )
    row = {
        "injection_id": original.index + 1,
        "instruction_count": original.instruction_count,
        "target_type": original.target_type,
        "target_name": original.target_name,
        "bit_position": original.bit_position,
        "hit_instance": original.hit_instance,
    }
    p = tmp_path / "faultlist.csv"
    with open(p, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        w.writeheader()
        w.writerow(row)
    with open(p, newline="") as f:
        rebuilt = FaultSpec.from_csv_row(next(csv.DictReader(f)))
    assert rebuilt.hit_instance == 17


def test_faultlist_csv_missing_hit_instance_defaults_zero():
    """A pre-existing faultlist with no hit_instance column loads with K=0,
    so old replay files keep working."""
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "6",
    })
    assert fs.hit_instance == 0


def test_faultlist_csv_negative_hit_instance_rejected():
    with pytest.raises(ValueError, match=r"negative hit_instance"):
        FaultSpec.from_csv_row({
            "injection_id": "1", "instruction_count": "100",
            "target_type": "register", "target_name": "x10",
            "bit_position": "6", "hit_instance": "-3",
        })


# ---------------------------------------------------------------------------
# Missing window_hit_count degrades K to 0
# ---------------------------------------------------------------------------

def test_missing_window_hit_count_degrades_to_zero(campaign_factory):
    """window_hit_count == 0 (golden never measured it) -> every spec K=0,
    i.e. first-hit."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    c = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf, window_hit_count=0
    )
    faultlist = c._generate_faultlist()
    assert all(fs.hit_instance == 0 for fs in faultlist)


def test_pc_drawn_from_histogram_not_stub_range(campaign_factory):
    """When a golden histogram is present, the injection PC is
    drawn from the histogram KEYS (the real in-loop PCs), NOT the
    symbol(fim_init)..symbol(fim_exit) stub range. The histogram PCs live well
    outside that 256-byte stub gap, proving the draw does not sample the
    fim_init marker body."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    # Real loop body PCs at 0x80000380.. -- nowhere near the stub gap
    # [0x1000, 0x1100] the fake symbols describe.
    loop_pcs = {0x80000380: 4096, 0x80000384: 4096, 0x80000390: 256}
    c = campaign_factory(
        extra="injection_mode: breakpoint\nnum_injections: 40",
        elf=elf, window_hits=loop_pcs,
    )
    faultlist = c._generate_faultlist()
    for fs in faultlist:
        assert fs.instruction_count in loop_pcs, (
            f"PC 0x{fs.instruction_count:x} not a histogram key -- still "
            f"sampling the stub range"
        )
    # The whole point: K now actually spreads (not all zero).
    assert any(fs.hit_instance > 0 for fs in faultlist), (
        "hit_instance never spread -- K stuck at 0 despite a real loop histogram"
    )


def test_hit_instance_bounded_by_per_pc_trip_count(campaign_factory):
    """Per-PC granularity: K for a given spec must respect THAT PC's own
    golden trip count, not a single global count. Build a non-uniform
    histogram and assert every spec's K < its drawn PC's trip count (and a PC
    seen exactly once gets K=0, never spread)."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    # Non-uniform: outer-loop PCs trip few times, inner-loop PCs trip many.
    hist = {pc: (3 if pc % 8 == 0 else 1)
            for pc in range(_SYMS["fim_init"], _SYMS["fim_exit"] + 1)}
    c = campaign_factory(
        extra="injection_mode: breakpoint\nnum_injections: 50",
        elf=elf, window_hits=hist,
    )
    faultlist = c._generate_faultlist()
    for fs in faultlist:
        trips = hist.get(fs.instruction_count, 0)
        assert 0 <= fs.hit_instance < max(trips, 1), (
            f"K={fs.hit_instance} exceeded PC 0x{fs.instruction_count:x} "
            f"trip count {trips}"
        )
        if trips <= 1:
            assert fs.hit_instance == 0, "single-trip PC must not spread"


def test_fim_breakpoint_marker_auto_pins_when_called(campaign_factory):
    """A CALLED fim_breakpoint() (its address is a window_hits key) pins the
    injection PC to that marker, with no inject_at_symbol in the config. This
    is the feeder default: the marker wins over the trip-count histogram so the
    draw never lands on the non-reproducible UART spin loop."""
    syms = dict(_SYMS, fim_breakpoint=0x80000400)
    elf = _FakeELF(syms, _TEXT_START, _TEXT_SIZE)
    # Histogram has both the spin loop (huge trips) and the marker (one per loop).
    hist = {0x800001c2: 119009, 0x80000400: 94}
    c = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf, window_hits=hist,
    )
    for _ in range(50):
        assert c._select_injection_address() == 0x80000400, (
            "called fim_breakpoint marker did not pin the injection PC"
        )


def test_uncalled_fim_breakpoint_marker_falls_through_to_histogram(campaign_factory):
    """The SDK links fim_breakpoint into every benchmark even when uncalled
    (no --gc-sections), so the symbol resolves but its address never executed
    -> it is NOT a window_hits key. Such a benchmark must fall through to the
    PC histogram, NOT get wrongly pinned to the unused stub."""
    syms = dict(_SYMS, fim_breakpoint=0x80000400)
    elf = _FakeELF(syms, _TEXT_START, _TEXT_SIZE)
    # Marker symbol exists but is absent from the histogram (never executed).
    loop_pcs = {0x80000380: 4096, 0x80000384: 256}
    c = campaign_factory(
        extra="injection_mode: breakpoint", elf=elf, window_hits=loop_pcs,
    )
    for _ in range(50):
        addr = c._select_injection_address()
        assert addr in loop_pcs, (
            f"0x{addr:x} not a histogram key -- uncalled marker wrongly pinned"
        )


def test_non_breakpoint_mode_never_spreads(campaign_factory):
    """Even with a window_hit_count present, a non-breakpoint mode keeps K=0:
    hit-instance is a breakpoint-only concept."""
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    c = campaign_factory(
        extra="injection_mode: timer", elf=elf, window_hit_count=50
    )
    faultlist = c._generate_faultlist()
    assert all(fs.hit_instance == 0 for fs in faultlist)


# ---------------------------------------------------------------------------
# Faultlist byte-identical for the same seed (determinism guard)
# ---------------------------------------------------------------------------

def test_faultlist_byte_identical_same_seed(campaign_factory):
    """Full faultlist (point + target + bits + K) is byte-identical across
    two generations with the same seed -- the load-bearing replay guarantee."""
    def gen():
        elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
        c = campaign_factory(
            extra="injection_mode: breakpoint", elf=elf,
            window_hit_count=50, seed=1234,
        )
        return [fs.to_dict() for fs in c._generate_faultlist()]

    assert gen() == gen()
