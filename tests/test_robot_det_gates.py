# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit gates for the determinism keys.

Covers the opt-in determinism keys used by serial-synchronized benchmarks:
- injection_pc_exclude parsing (raw ranges + symbol dicts) and filtering
- absence of the key leaves the draw population untouched (parity)

These are pure-logic tests (no simulator); the live gates run in the rig.
"""
import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignSetupError
from fim.utils.prng import SeededPRNG


class _FakeElf:
    def __init__(self, symbols):
        self._symbols = symbols

    def get_symbol_address(self, name):
        return self._symbols[name]


class _FakeLogger:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass


class _Stub(BaseCampaign):
    # Bypass the ABC: the tests exercise concrete helpers only.
    def _select_injection_target(self):  # pragma: no cover
        raise NotImplementedError
    def inject_fault(self, *a, **k):  # pragma: no cover
        raise NotImplementedError


def _campaign(config, symbols=None):
    c = object.__new__(_Stub)
    c.config = config
    c.elf_parser = _FakeElf(symbols or {})
    c.logger = _FakeLogger()
    return c


def test_no_key_returns_empty():
    c = _campaign({})
    assert c._injection_pc_exclusions() == []


def test_raw_range_parsing():
    c = _campaign({'injection_pc_exclude': ['0x800001be-0x800001c4']})
    assert c._injection_pc_exclusions() == [(0x800001be, 0x800001c4)]


def test_symbol_range_parsing():
    c = _campaign(
        {'injection_pc_exclude': [
            {'symbol': 'uart_getc', 'offset_start': 4, 'offset_end': 0xa}]},
        symbols={'uart_getc': 0x800001ba})
    assert c._injection_pc_exclusions() == [(0x800001be, 0x800001c4)]


def test_reversed_range_rejected():
    c = _campaign({'injection_pc_exclude': ['0x2000-0x1000']})
    with pytest.raises(CampaignSetupError):
        c._injection_pc_exclusions()


def test_malformed_entry_rejected():
    c = _campaign({'injection_pc_exclude': [{'nonsense': 1}]})
    with pytest.raises(CampaignSetupError):
        c._injection_pc_exclusions()


def test_cache_is_stable():
    c = _campaign({'injection_pc_exclude': ['0x10-0x20']})
    assert c._injection_pc_exclusions() is c._injection_pc_exclusions()


def _draw_campaign(exclude, window_hits, seed=1234):
    c = _campaign(
        {'injection_pc_exclude': exclude, 'injection_mode': 'breakpoint'})
    c.window_hits = dict(window_hits)
    c.prng = SeededPRNG(seed)
    return c


# Serial-polling histogram: spin PCs with huge wall-dependent trips
# plus real loop PCs with deterministic trips.
SPIN = {0x800001be: 8_000_000, 0x800001c2: 8_000_000, 0x800001c4: 8_000_000}
REAL = {0x800003d2: 94, 0x800003e8: 94, 0x80000356: 94, 0x8000036c: 94}


def test_excluded_pcs_never_drawn():
    c = _draw_campaign(['0x800001be-0x800001c4'], {**SPIN, **REAL})
    for _ in range(500):
        pc = c._select_injection_address()
        assert pc in REAL, hex(pc)


def test_no_exclusion_spins_dominate():
    # Sanity: without exclusion the trip-weighted draw lands on spin PCs
    # essentially always (24M spin trips vs 376 real).
    c = _draw_campaign([], {**SPIN, **REAL})
    drawn_spin = sum(1 for _ in range(200)
                     if c._select_injection_address() in SPIN)
    assert drawn_spin >= 195


def test_all_excluded_raises():
    from fim.campaigns.base_campaign import CampaignExecutionError
    c = _draw_campaign(['0x80000000-0x90000000'], {**SPIN, **REAL})
    with pytest.raises(CampaignExecutionError):
        c._select_injection_address()


def test_draw_population_unchanged_without_key():
    # Parity: same seed, key absent vs empty list -> identical draw sequence.
    a = _draw_campaign([], {**SPIN, **REAL}, seed=42)
    b = _campaign({'injection_mode': 'breakpoint'})
    b.window_hits = {**SPIN, **REAL}
    b.prng = SeededPRNG(42)
    seq_a = [a._select_injection_address() for _ in range(50)]
    seq_b = [b._select_injection_address() for _ in range(50)]
    assert seq_a == seq_b
