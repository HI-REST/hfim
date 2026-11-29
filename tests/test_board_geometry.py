# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Board geometry round-trip."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml


_BOARDS = Path(__file__).resolve().parent.parent / "fim" / "configs" / "boards"
_BOARD_FILES = ("xuantie_c906.yaml", "raspberry_pi_5.yaml")


@pytest.mark.parametrize("fname", _BOARD_FILES)
def test_both_boards_parse(fname):
    """Board YAMLs parse + have the documented sections."""
    p = _BOARDS / fname
    assert p.is_file(), f"missing {p}"
    spec = yaml.safe_load(p.read_text())
    for section in ("board", "cpu", "cache", "memory"):
        assert section in spec, (
            f"{fname}: missing top-level section {section!r}"
        )


def test_l2_declaration():
    """C906 has no L2, Pi 5 has L2."""
    c906 = yaml.safe_load((_BOARDS / "xuantie_c906.yaml").read_text())
    pi5 = yaml.safe_load((_BOARDS / "raspberry_pi_5.yaml").read_text())

    c906_l2 = c906.get("cache", {}).get("l2", {})
    pi5_l2 = pi5.get("cache", {}).get("l2", {})

    assert c906_l2.get("enabled") is False, (
        f"C906 should declare l2.enabled=false, got "
        f"{c906_l2.get('enabled')!r}"
    )
    assert pi5_l2.get("enabled") is True, (
        f"Pi 5 should declare l2.enabled=true, got "
        f"{pi5_l2.get('enabled')!r}"
    )
    # Pi 5 L2 must have non-zero geometry.
    for k in ("size", "assoc"):
        assert pi5_l2.get(k), (
            f"Pi 5 l2 missing {k}"
        )


def test_cache_geometry_loaded(tmp_path):
    """The framework reaches L1D geometry from both boards
    via the same code path.

    We don't construct a full CacheCampaign (that needs a benchmark
    on disk + valid faultlist). Instead we exercise the YAML parser
    on both boards and check the shared key shape.
    """
    for fname in _BOARD_FILES:
        spec = yaml.safe_load((_BOARDS / fname).read_text())
        l1d = spec.get("cache", {}).get("l1d", {})
        for k in ("size", "assoc"):
            assert l1d.get(k), (
                f"{fname}: cache.l1d missing {k!r} - "
                f"the cache_set/cache_way validators rely "
                f"on this key being present."
            )
