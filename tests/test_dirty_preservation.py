# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Dirty/clean preservation across classify_batch.

Tests the two producer snapshots (cache_evicted_dirty,
tag_verdict_snapshot) and the override hooks' use of them when
classify_batch has overwritten result.outcome from UART/state.

Silicon-faithfulness: latent_dirty vs latent_clean and tag_false_hit
vs tag_latent are NOT interchangeable. Collapsing them silently
loses real SDC events in the accounting.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from types import SimpleNamespace


def _write_stderr(tmp_path: Path, body: str) -> str:
    d = tmp_path / "inj"
    d.mkdir()
    (d / "gem5_stderr.log").write_text(textwrap.dedent(body))
    return str(d)


def test_cache_producer_emits_dirty_snapshot_true(tmp_path):
    """A13b2.1 - latent_dirty marker -> cache_evicted_dirty=True."""
    from fim.core.gem5_producers import parse_cache_ecc_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc:2839: info: FIM-ECC registered blkAddr=0x6e080 offset=26 mask=0x20 is_check_bit=0 ecc_enabled=0
        src/mem/cache/base.cc:3038: info: FIM-ECC latent_dirty at 0x6e080 offset=26 mask=0x20 (end-of-sim drain)
    """)

    out = parse_cache_ecc_verdict(outdir)
    assert out["cache_evicted_unread"] is True
    assert out["cache_evicted_dirty"] is True
    assert out["outcome"] == "latent_dirty"


def test_cache_producer_emits_dirty_snapshot_false(tmp_path):
    """A13b2.1 - latent_clean marker -> cache_evicted_dirty=False."""
    from fim.core.gem5_producers import parse_cache_ecc_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc:2839: info: FIM-ECC registered blkAddr=0x6e080 offset=26 mask=0x20 is_check_bit=0 ecc_enabled=0
        src/mem/cache/base.cc:3038: info: FIM-ECC latent_clean at 0x6e080 offset=26 mask=0x20 (end-of-sim drain)
    """)

    out = parse_cache_ecc_verdict(outdir)
    assert out["cache_evicted_unread"] is True
    assert out["cache_evicted_dirty"] is False
    assert out["outcome"] == "latent_clean"


def test_cache_producer_no_dirty_snapshot_when_no_latent(tmp_path):
    """A13b2.1 - no latent marker -> cache_evicted_dirty key absent."""
    from fim.core.gem5_producers import parse_cache_ecc_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc:2900: info: FIM-ECC corrected bits=1 offset=4 mask=0x01
    """)

    out = parse_cache_ecc_verdict(outdir)
    assert "cache_evicted_dirty" not in out


def test_tag_producer_emits_verdict_snapshot_false_hit(tmp_path):
    """A13b2.2 - false_hit verdict -> tag_verdict_snapshot=tag_false_hit."""
    from fim.core.gem5_producers import parse_tag_parity_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc: info: FIM-TAG registered set=12 way=3
        src/mem/cache/base.cc: info: FIM-TAG false_hit set=12 way=3
    """)

    out = parse_tag_parity_verdict(outdir)
    assert out["tag_fault_engaged"] is True
    assert out["outcome"] == "tag_false_hit"
    assert out["tag_verdict_snapshot"] == "tag_false_hit"


def test_tag_producer_emits_verdict_snapshot_false_miss(tmp_path):
    """A13b2.2 - false_miss verdict -> tag_verdict_snapshot=tag_false_miss."""
    from fim.core.gem5_producers import parse_tag_parity_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc: info: FIM-TAG registered set=12 way=3
        src/mem/cache/base.cc: info: FIM-TAG false_miss set=12 way=3
    """)

    out = parse_tag_parity_verdict(outdir)
    assert out["outcome"] == "tag_false_miss"
    assert out["tag_verdict_snapshot"] == "tag_false_miss"


def test_tag_producer_no_snapshot_when_no_verdict(tmp_path):
    """A13b2.2 - registered-only -> tag_verdict_snapshot=tag_latent (the outcome assigned)."""
    from fim.core.gem5_producers import parse_tag_parity_verdict

    outdir = _write_stderr(tmp_path, """\
        src/mem/cache/base.cc: info: FIM-TAG registered set=12 way=3
    """)

    out = parse_tag_parity_verdict(outdir)
    # registered-only triggers the default tag_latent fallback
    assert out["outcome"] == "tag_latent"
    assert out["tag_verdict_snapshot"] == "tag_latent"


def test_cache_override_restores_latent_dirty_from_snapshot():
    """A13b2.3 - classify_batch overwrote outcome to masked but the
    producer's cache_evicted_dirty=True snapshot survives. Override
    must restore latent_dirty, not silently default to latent_clean.
    """
    from fim.analysis.classifier import override_outcome_for_cache_ecc

    result = SimpleNamespace(
        outcome="masked",
        cache_ecc_engaged=False,
        cache_evicted_unread=True,
        cache_evicted_dirty=True,
        cache_ecc_corrected=None,
        cache_ecc_detected_bits=None,
        ecc_false_correct=False,
    )

    override_outcome_for_cache_ecc(result)
    assert result.outcome == "latent_dirty"


def test_cache_override_defaults_to_latent_clean_when_snapshot_false():
    """A13b2.3 - classify_batch overwrote outcome AND snapshot says
    clean -> override sets latent_clean (the correct silicon answer).
    """
    from fim.analysis.classifier import override_outcome_for_cache_ecc

    result = SimpleNamespace(
        outcome="masked",
        cache_ecc_engaged=False,
        cache_evicted_unread=True,
        cache_evicted_dirty=False,
        cache_ecc_corrected=None,
        cache_ecc_detected_bits=None,
        ecc_false_correct=False,
    )

    override_outcome_for_cache_ecc(result)
    assert result.outcome == "latent_clean"


def test_cache_override_falls_back_to_clean_when_snapshot_missing():
    """A13b2.3 - back-compat: no snapshot attribute -> default to
    latent_clean (matches the pre-13b2 behaviour for old result objects).
    """
    from fim.analysis.classifier import override_outcome_for_cache_ecc

    result = SimpleNamespace(
        outcome="masked",
        cache_ecc_engaged=False,
        cache_evicted_unread=True,
        # cache_evicted_dirty intentionally absent
        cache_ecc_corrected=None,
        cache_ecc_detected_bits=None,
        ecc_false_correct=False,
    )

    override_outcome_for_cache_ecc(result)
    assert result.outcome == "latent_clean"


def test_tag_override_restores_false_hit_from_snapshot():
    """A13b2.4 - classify_batch overwrote outcome to masked but the
    producer's tag_verdict_snapshot=tag_false_hit survives. Override
    must restore tag_false_hit, not collapse to tag_latent.
    """
    from fim.analysis.classifier import override_outcome_for_tag_parity

    result = SimpleNamespace(
        outcome="masked",
        tag_fault_engaged=True,
        tag_verdict_snapshot="tag_false_hit",
    )

    override_outcome_for_tag_parity(result)
    assert result.outcome == "tag_false_hit"


def test_tag_override_restores_false_miss_from_snapshot():
    """A13b2.4 - same shape for tag_false_miss."""
    from fim.analysis.classifier import override_outcome_for_tag_parity

    result = SimpleNamespace(
        outcome="masked",
        tag_fault_engaged=True,
        tag_verdict_snapshot="tag_false_miss",
    )

    override_outcome_for_tag_parity(result)
    assert result.outcome == "tag_false_miss"


def test_tag_override_falls_back_to_latent_when_snapshot_missing():
    """A13b2.4 - back-compat: no snapshot -> default tag_latent."""
    from fim.analysis.classifier import override_outcome_for_tag_parity

    result = SimpleNamespace(
        outcome="masked",
        tag_fault_engaged=True,
        # tag_verdict_snapshot intentionally absent
    )

    override_outcome_for_tag_parity(result)
    assert result.outcome == "tag_latent"
