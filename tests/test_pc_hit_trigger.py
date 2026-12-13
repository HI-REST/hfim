# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A large breakpoint-mode hit instance is counted by the icount plugin.

gdb's ignore count stops the machine on every hit before the K-th; for a
hot loop PC (hundreds of thousands of hits) that never arrives in time.
From PC_TRIGGER_MIN_HITS on, QEMU starts with the plugin's PC-hit trigger
armed; below it, nothing changes.
"""
import tempfile
from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from fim.campaigns.base_campaign import BaseCampaign, PC_TRIGGER_MIN_HITS


def _campaign(plugin="/q/plugins/libicount_breakpoint.so", fim_init=0x80000444, config=None):
    elf = MagicMock()
    elf.has_symbol.side_effect = lambda s: s == "fim_init" and fim_init is not None
    elf.get_symbol_address.return_value = fim_init
    c = SimpleNamespace(
        config=config or {},
        qemu=SimpleNamespace(plugin_path="stale", plugin_args="stale"),
        elf_parser=elf, logger=MagicMock(),
        _pc_trigger_plugin=plugin, _pc_trigger_path="stale")
    c._stop_witness_arg = MethodType(BaseCampaign._stop_witness_arg, c)
    c._trigger_file = MethodType(BaseCampaign._trigger_file, c)
    return c


@pytest.fixture(autouse=True)
def _trigger_dirs_in_tmp_path(tmp_path, monkeypatch):
    # The arming code makes its private marker directory with mkdtemp; keep
    # it under this test's tmp_path so no hfim-triggers-* directory is left.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def test_small_hit_instance_stays_with_gdb():
    c = _campaign()
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, PC_TRIGGER_MIN_HITS - 1))
    assert c._pc_trigger_path is None
    assert c.qemu.plugin_path is None and c.qemu.plugin_args == ""


def test_large_hit_instance_arms_the_plugin_from_fim_init():
    c = _campaign()
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, 409919))
    assert c.qemu.plugin_path == "/q/plugins/libicount_breakpoint.so"
    args = c.qemu.plugin_args
    assert "target_pc=0x80000330" in args
    assert "target_pc_hits=409919" in args
    assert f"trigger={c._pc_trigger_path}" in args
    assert "fim_init_addr=0x80000444" in args


def test_without_the_plugin_gdb_still_does_it():
    c = _campaign(plugin=None)
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, 409919))
    assert c._pc_trigger_path is None and c.qemu.plugin_path is None
    c.logger.warning.assert_called_once()


def test_not_breakpoint_mode_means_nothing_armed():
    c = _campaign()
    BaseCampaign._arm_pc_hit_trigger(c, None)
    assert c._pc_trigger_path is None


def test_program_ending_before_the_hit_is_a_retryable_miss(tmp_path):
    """The plugin writes "fim_exit <hits>" when the program ends first: the
    drawn hit does not occur in this run, which the caller retries."""
    import pytest
    from fim.campaigns.base_campaign import CampaignExecutionError
    trigger = tmp_path / "t.trigger"
    trigger.write_text("fim_exit 218\n")
    c = SimpleNamespace(
        gdb=SimpleNamespace(start_resume=lambda *a, **k: [],
                            pending_resume_rejection=lambda: None),
        qemu=SimpleNamespace(get_exit_status=lambda: (False, None)),
        logger=MagicMock())
    with pytest.raises(CampaignExecutionError, match="without hitting breakpoint"):
        BaseCampaign._run_to_plugin_trigger(c, str(trigger), 1, "hit 3940 of 0x80004fae")
    assert not trigger.exists()


def test_multi_cluster_machine_sends_any_hit_instance_to_the_plugin():
    """There each gdb stop is detected by polling, ~0.5 s a hit. (A
    PolarFire firmware boot without a board.yaml counts as multi-cluster.)"""
    import warnings
    fw = {"firmware_path": "hss.elf", "num_cores": 5}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        c = _campaign(config=fw)
        BaseCampaign._arm_pc_hit_trigger(c, (0x80005f00, 900))
        assert "target_pc_hits=900" in c.qemu.plugin_args
        c = _campaign(config=fw)
        BaseCampaign._arm_pc_hit_trigger(c, (0x80005f00, 0))
        assert c._pc_trigger_path is None


def test_virt_keeps_small_hit_instances_on_gdb():
    c = _campaign(config={})
    BaseCampaign._arm_pc_hit_trigger(c, (0x80005f00, 900))
    assert c._pc_trigger_path is None


def test_package_plugin_without_the_feature_stays_on_gdb():
    """An older packaged plugin ignores target_pc silently: do not arm it."""
    c = _campaign()
    c._qemu_sim_package = True
    c._plugin_features = {"prearm_icount"}
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, 409919))
    assert c._pc_trigger_path is None
    assert "pc_hit_trigger" in c.logger.warning.call_args.args[-1]


def test_package_plugin_that_declares_it_is_used():
    c = _campaign()
    c._qemu_sim_package = True
    c._plugin_features = {"prearm_icount", "pc_hit_trigger"}
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, 409919))
    assert "target_pc_hits=409919" in c.qemu.plugin_args


def test_fim_exit_detection_is_not_read_as_a_qemu_error():
    """pktqueue's fim_exit(1) is DETECTED even if QEMU's stderr already has
    the line it prints when the campaign stops it."""
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(injection_id=1, instruction_count=0, target_type="memory",
                        target_name="headers", bit_position=0,
                        original_value=0, faulty_value=1)
    r.exit_code = 1
    r.exit_code_from_fim_exit = True
    c = SimpleNamespace(qemu=SimpleNamespace(
        qemu_error_line=lambda: "qemu-system-riscv64: some error"))
    BaseCampaign._flag_qemu_self_exit(c, r)
    assert not r.error_message


def test_signal_acknowledgement_is_not_a_qemu_error(tmp_path):
    from fim.core.qemu_controller import QEMUController
    elf = tmp_path / "e.elf"; elf.touch(); q = tmp_path / "qemu"; q.touch()
    c = QEMUController(elf_path=str(elf), qemu_binary=str(q))
    c._stderr_lines = ["qemu-system-riscv64: terminating on signal 15 from pid 42 (python3)"]
    assert c.qemu_error_line() is None
    c._stderr_lines.append("qemu-system-riscv64: loadvm failed")
    assert c.qemu_error_line() == "qemu-system-riscv64: loadvm failed"


def test_a_plugin_with_the_stop_witness_records_where_the_pc_hit_stopped():
    c = _campaign()
    c._qemu_sim_package = True
    c._plugin_features = {"pc_hit_trigger", "stop_witness"}
    BaseCampaign._arm_pc_hit_trigger(c, (0x80000330, 409919))
    assert f",witness={c._pc_trigger_path}.witness" in c.qemu.plugin_args
    assert c._stop_witness_path == c._pc_trigger_path + ".witness"
