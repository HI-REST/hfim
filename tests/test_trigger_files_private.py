# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The icount plugin's marker files (trigger, prearm, hang, PC-hit trigger)
are trusted by their presence alone, and their names are on the QEMU command
line, which every local user can read. They were tempfile.mktemp() names in
the shared temp directory, so another user could create one first and make
the campaign see a hang (TIMEOUT) or a reached target that never happened.

They are now made inside a directory of the campaign that only its user can
enter, through the real arming code (_start_qemu_for_injection and
_arm_pc_hit_trigger), and that directory goes at teardown.
"""

import os
import stat
import tempfile
from typing import Tuple

import pytest

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, PC_TRIGGER_MIN_HITS
from fim.core.configuration.frozen import with_changes


class _Campaign(BaseCampaign):
    def inject_fault(self, target, fault_model, bit_position=None):
        return (0, 0, 0)

    def _select_injection_target(self) -> Tuple[str, str]:
        return ("register", "x10")


class _StubQEMU:
    plugin_args = ""
    plugin_path = None

    def stop(self):
        pass

    def start(self, *a, **k):
        raise RuntimeError("stop here")


@pytest.fixture
def campaign(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"""
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
min_instructions: 100
max_instructions: 10000
injection_mode: icount
hang_icount_factor: 1.5
output_dir: "{tmp_path / 'results'}"
""")
    c = _Campaign(str(cfg))
    c.fim_init_icount = 1000
    c.total_instructions = 10000
    c._resolve_hang_icount()
    c.qemu = _StubQEMU()
    c._ckpt = "ckpt"
    c.config = with_changes(c.config, injection_mode="icount")
    c._effective_precise_stop_margin = lambda relative_target: 100
    yield c
    getattr(c, "_remove_trigger_dir", lambda: None)()


def _arm(c, target):
    try:
        c._start_qemu_for_injection(target_instruction=target, injection_id=1)
    except CampaignExecutionError:
        pass
    return dict(kv.split("=", 1) for kv in c.qemu.plugin_args.split(","))


def _assert_private(path):
    d = os.path.dirname(path)
    assert os.path.realpath(d) != os.path.realpath(tempfile.gettempdir()), \
        f"{path} is in the shared temp directory"
    st = os.lstat(d)
    assert stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o700, oct(st.st_mode)
    assert st.st_uid == os.getuid()
    assert not os.path.exists(path), "the marker exists before the plugin made it"


def test_icount_markers_are_in_a_private_directory(campaign):
    args = _arm(campaign, 5000)
    paths = [args["trigger"], args["prearm_file"], args["hang_trigger"]]
    for p in paths:
        _assert_private(p)
    assert len({os.path.dirname(p) for p in paths}) == 1
    assert len(set(paths)) == 3


def test_each_injection_gets_new_names_in_the_same_directory(campaign):
    first = _arm(campaign, 5000)
    second = _arm(campaign, 6000)
    assert first["trigger"] != second["trigger"]
    assert first["hang_trigger"] != second["hang_trigger"]
    assert os.path.dirname(first["trigger"]) == os.path.dirname(second["trigger"])


def test_pc_hit_trigger_is_in_the_private_directory(campaign):
    campaign._pc_trigger_plugin = "/q/plugins/libicount_breakpoint.so"
    campaign._arm_pc_hit_trigger((0x80000330, PC_TRIGGER_MIN_HITS + 1))
    _assert_private(campaign._pc_trigger_path)


def test_stop_witness_is_in_the_private_directory(campaign):
    campaign._plugin_features = {"pc_hit_trigger", "stop_witness"}
    campaign._pc_trigger_plugin = "/q/plugins/libicount_breakpoint.so"
    campaign._arm_pc_hit_trigger((0x80000330, PC_TRIGGER_MIN_HITS + 1))
    witness = campaign._stop_witness_path
    assert witness and f"witness={witness}" in campaign.qemu.plugin_args
    assert os.path.dirname(witness) == os.path.dirname(campaign._pc_trigger_path)
    _assert_private(witness)


def test_teardown_removes_the_directory(campaign):
    args = _arm(campaign, 5000)
    d = os.path.dirname(args["trigger"])
    campaign.gdb = None
    campaign.teardown()
    assert not os.path.exists(d)
