# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""U54 multi-cluster campaign target_cluster support (offline).

Verifies the campaign-level plumbing that lets a campaign config say "inject
into U54 hart K in the u-cluster" and have it reach
GDBController.select_hart(K, cluster=1), plus the config validation for the
`target_cluster` field. NO real QEMU here (that is the live gate); these
are pure config + dispatch-wiring unit tests.

Assertions:
  config - target_cluster validates: non-negative int, needs num_cores>1,
                  rejected beyond the clusters the board.yaml declares
                  (cpu.clusters; none declared is one), accepted on a
                  heterogeneous board.
  dispatch - _select_target_hart() forwards target_cluster to
                  select_hart(cluster=...); single-core stays a no-op; the
                  default path (cluster 0) is unchanged.
  result - _stamp_target_core() records target_cluster in the CSV row
                  for multicore, blank for single-core.
"""
from __future__ import annotations

import pytest

from fim.utils.config import apply_defaults, validate_config, ConfigValidationError


def _base_config(**overrides):
    cfg = {
        "benchmark": "u54_livewindow",
        "seed": 42,
        "num_injections": 10,
        "target_types": ["register"],
        "target_registers": ["x10", "x11"],
        "fault_model": "single_bit_flip",
        "timeout": 30,
    }
    cfg.update(overrides)
    return apply_defaults(cfg)


# ---------------------------------------------------------------------------
# target_cluster config validation
# ---------------------------------------------------------------------------

@pytest.fixture
def two_cluster_board(tmp_path):
    """A board.yaml with an E51 cluster and a U54 cluster."""
    path = tmp_path / "board.yaml"
    path.write_text("cpu:\n  clusters: 2\n")
    return str(path)


class TestTargetClusterValidation:
    def test_cluster_zero_default_ok(self):
        """No target_cluster (default 0) validates clean, on any board."""
        validate_config(_base_config(num_cores=4, target_core=1,
                                     injection_mode="breakpoint"))

    def test_cluster_on_heterogeneous_board_ok(self, two_cluster_board):
        """target_cluster=1 on a board that declares two clusters."""
        validate_config(_base_config(
            num_cores=4, target_core=2, target_cluster=1,
            board_spec=two_cluster_board, injection_mode="breakpoint",
        ))

    def test_cluster_beyond_the_board_rejected(self, two_cluster_board):
        with pytest.raises(ConfigValidationError, match="board has 2 clusters"):
            validate_config(_base_config(
                num_cores=4, target_cluster=2,
                board_spec=two_cluster_board, injection_mode="breakpoint",
            ))

    def test_cluster_negative_rejected(self):
        with pytest.raises(ConfigValidationError, match="non-negative"):
            validate_config(_base_config(
                num_cores=4, target_cluster=-1,
                injection_mode="breakpoint",
            ))

    def test_cluster_non_integer_rejected(self):
        with pytest.raises(ConfigValidationError, match="non-negative integer"):
            validate_config(_base_config(
                num_cores=4, target_cluster="1",
                injection_mode="breakpoint",
            ))

    def test_cluster_without_num_cores_rejected(self):
        """target_cluster>0 needs num_cores>1."""
        with pytest.raises(ConfigValidationError, match="num_cores>1"):
            validate_config(_base_config(
                target_cluster=1, injection_mode="breakpoint",
            ))

    def test_cluster_on_a_board_without_clusters_rejected(self):
        """A board that declares no clusters (QEMU virt) has one, so a
        non-zero cluster is an error."""
        with pytest.raises(ConfigValidationError, match="board has 1 cluster "):
            validate_config(_base_config(
                num_cores=4, target_cluster=1, injection_mode="breakpoint",
            ))


# ---------------------------------------------------------------------------
# Dispatch wiring: cluster forwarded, result stamped
# ---------------------------------------------------------------------------

class _RecordingGdb:
    """Captures select_hart(hart, cluster) calls without a real GDB."""
    def __init__(self):
        self.calls = []

    def select_hart(self, hart, cluster=0):
        self.calls.append((hart, cluster))


class _Harness:
    """Minimal stand-in exposing the base-campaign hart-selection helpers.

    We import the unbound methods from BaseCampaign and bind them to this
    lightweight object so we test the exact dispatch logic without spinning
    up a full campaign (QEMU, ELF, checkpoints).
    """
    from fim.campaigns.base_campaign import BaseCampaign as _B
    campaign_spec = _B.campaign_spec   # the campaign View, built from self.config

    def __init__(self, config, gdb):
        self.config = config
        self.gdb = gdb
        self._last_actual_pc = None
        import logging
        self.logger = logging.getLogger("harness")


def _select_target_hart(config, gdb):
    from fim.campaigns.base_campaign import BaseCampaign
    h = _Harness(config, gdb)
    BaseCampaign._select_target_hart(h)


def _stamp(config):
    from fim.campaigns.base_campaign import BaseCampaign, InjectionResult
    h = _Harness(config, None)
    r = InjectionResult(injection_id=0, instruction_count=0,
                        target_type="register", target_name="x10",
                        original_value=0, faulty_value=8, bit_position=3)
    BaseCampaign._stamp_target_core(h, r)
    return r


class TestClusterDispatch:
    def test_u54_cluster_forwarded_to_select_hart(self):
        """num_cores>1 + target_cluster=1 -> select_hart(core, cluster=1)."""
        gdb = _RecordingGdb()
        _select_target_hart(
            {"num_cores": 4, "target_core": 2, "target_cluster": 1}, gdb)
        assert gdb.calls == [(2, 1)]

    def test_no_target_cluster_defaults_to_cluster_zero(self):
        """No target_cluster -> cluster defaults 0 (byte-identical to single-cluster)."""
        gdb = _RecordingGdb()
        _select_target_hart({"num_cores": 2, "target_core": 1}, gdb)
        assert gdb.calls == [(1, 0)]

    def test_single_core_is_noop(self):
        """num_cores<=1 selects nothing (default single-core path)."""
        gdb = _RecordingGdb()
        _select_target_hart({"num_cores": 1, "target_core": 0}, gdb)
        assert gdb.calls == []


class TestClusterStamp:
    def test_multicore_stamps_core_and_cluster(self):
        r = _stamp({"num_cores": 4, "target_core": 3, "target_cluster": 1})
        assert r.target_core == 3
        assert r.target_cluster == 1
        d = r.to_dict()
        assert d["target_core"] == 3
        assert d["target_cluster"] == 1

    def test_single_core_leaves_blank(self):
        r = _stamp({"num_cores": 1})
        assert r.target_core is None
        assert r.target_cluster is None
        d = r.to_dict()
        assert d["target_core"] == ""
        assert d["target_cluster"] == ""


class TestInjectedHartPc:
    """A register flip lands on target_core, which need not be the hart that
    stopped at the drawn point: its own pc is recorded as target_pc."""

    def test_target_pc_is_recorded_and_consumed(self):
        from fim.campaigns.base_campaign import BaseCampaign, InjectionResult
        h = _Harness({"num_cores": 5, "target_core": 1, "target_cluster": 1}, None)
        h._last_target_pc = 0x80000370
        r = InjectionResult(injection_id=0, instruction_count=0,
                            target_type="register", target_name="x10",
                            original_value=0, faulty_value=8, bit_position=3)
        BaseCampaign._stamp_target_core(h, r)
        assert r.to_dict()["target_pc"] == "0x80000370"
        assert h._last_target_pc is None        # not carried to the next row

    def test_blank_when_not_recorded(self):
        r = _stamp({"num_cores": 1})
        assert r.to_dict()["target_pc"] == ""
