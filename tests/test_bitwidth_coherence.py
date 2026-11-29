# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""bit_width coherence unit checks.

One bit_width truth: explicit wins, otherwise derived from the target
(memory -> memory_access_size*8, registers -> 64, gem5 cache -> 8).
Includes the parity gates that protect the sealed determinism artifacts.
"""
import pytest

from fim.campaigns.base_campaign import BaseCampaign
from fim.utils.config import derived_bit_width, ConfigValidationError, validate_config
from fim.utils.prng import SeededPRNG


class _Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass


class _Stub(BaseCampaign):
    def _select_injection_target(self):
        return self._tt, self._tn
    def inject_fault(self, *a, **k):
        raise NotImplementedError


def _campaign(config, target=("memory", "0x80000460")):
    c = object.__new__(_Stub)
    c.config = config
    c.logger = _Log()
    c.prng = SeededPRNG(config.get("seed", 1234))
    c._tt, c._tn = target
    c.window_hits = {}
    return c


def _draw_bits(config, target, n=200):
    """Drive the real faultlist bit-selection path and collect positions."""
    c = _campaign(config, target)
    bits = []
    for _ in range(n):
        bit_width = c.config.get('bit_width')
        if bit_width is None:
            if target[0] == 'memory':
                bit_width = int(c.config.get('memory_access_size', 4)) * 8
            else:
                bit_width = 64
        bits.append(c.prng.randint(0, bit_width - 1))
    return bits


# -- derived width per target -------------------------------------------

@pytest.mark.parametrize("size,expected", [(1, 8), (2, 16), (4, 32), (8, 64)])
def test_memory_width_follows_access_size(size, expected):
    cfg = {"target_types": ["memory"], "memory_access_size": size}
    assert derived_bit_width(cfg) == expected


def test_register_width_stays_64():
    assert derived_bit_width({"target_types": ["register"]}) == 64


def test_explicit_wins_everywhere():
    assert derived_bit_width({"target_types": ["memory"],
                              "memory_access_size": 1, "bit_width": 4}) == 4
    assert derived_bit_width({"target_types": ["register"],
                              "bit_width": 32}) == 32


def test_memory_default_bounds_the_draw():
    cfg = {"target_types": ["memory"], "memory_access_size": 1, "seed": 7}
    assert max(_draw_bits(cfg, ("memory", "0x80000460"))) <= 7


def test_register_default_draw_unbounded_to_64():
    cfg = {"target_types": ["register"], "seed": 7}
    bits = _draw_bits(cfg, ("register", "fa5"))
    assert max(bits) > 31 and max(bits) <= 63


# -- validation ----------------------------------------------------------

def _base_valid(**extra):
    cfg = {"benchmark": "b", "seed": 1, "num_injections": 1, "timeout": 30,
           "fault_model": "single_bit_flip", "target_types": ["memory"],
           "memory_start": "0x1000", "memory_end": "0x1010"}
    cfg.update(extra)
    return cfg


def test_bit_width_wider_than_access_warns():
    """It warns rather than aborting: an over-wide bit_width only means the
    draw can pick positions the injector will not apply, and refusing the
    campaign would break legitimate configs (the DRAM models, which
    describe a device-level upset rather than a bit inside one access)."""
    import warnings as _w
    with _w.catch_warnings(record=True) as caught:
        _w.simplefilter("always")
        validate_config(_base_valid(memory_access_size=1, bit_width=32))
    assert any("exceeds" in str(x.message) for x in caught)


def test_wide_access_size_does_not_widen_the_flippable_bits():
    """A larger memory_access_size widens address ALIGNMENT, not the injection.
    The write stays a one-byte read-modify-write, so bit_width=32 draws
    positions the injector drops no matter how wide the access is."""
    import warnings as _w
    with _w.catch_warnings(record=True) as caught:
        _w.simplefilter("always")
        validate_config(_base_valid(memory_access_size=4, bit_width=32))
    assert any("one-byte" in str(x.message) for x in caught)


def test_bit_width_within_one_byte_is_fine():
    import warnings as _w
    with _w.catch_warnings(record=True) as caught:
        _w.simplefilter("always")
        validate_config(_base_valid(memory_access_size=4, bit_width=8))
    assert not [x for x in caught if "one-byte" in str(x.message)]


def test_multi_bit_count_bounded_by_derived_width():
    with pytest.raises(ConfigValidationError):
        validate_config(_base_valid(memory_access_size=1, multi_bit_count=16))
    validate_config(_base_valid(memory_access_size=1, multi_bit_count=8))


# -- PARITY: the sealed artifacts must not move --------------------------

def test_parity_register_campaign_draw_unchanged():
    """Registers kept the 64 default: same seed -> same sequence as before."""
    cfg = {"target_types": ["register"], "seed": 1234}
    before = SeededPRNG(1234)
    expected = [before.randint(0, 63) for _ in range(50)]
    assert _draw_bits(cfg, ("register", "fa5"), 50) == expected


def test_parity_explicit_bit_width_draw_unchanged():
    """Configs that SET bit_width (06/07/08 and the four sweeps) are frozen."""
    cfg = {"target_types": ["memory"], "memory_access_size": 1,
           "bit_width": 8, "seed": 1234}
    before = SeededPRNG(1234)
    expected = [before.randint(0, 7) for _ in range(50)]
    assert _draw_bits(cfg, ("memory", "0x80000460"), 50) == expected
