# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One width rule for a memory fault, on every backend.

A memory fault is an address, a width of memory_access_size bytes and the
distinct bit positions inside that width. The fault list draws only those
bits, a replay accepts exactly those bits, every backend writes exactly
those bytes, and a write whose result is not that fault is an
infrastructure failure, never a masked run.

Offline: gem5 and the board are never started; the gem5 command line is
captured and its injection report is written by the test.
"""

import csv
import json
import os
import warnings
from unittest.mock import patch

import pytest
import yaml

from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec
from fim.campaigns.memory_campaign import MemoryCampaign
from fim.core.gem5_controller import GEM5Controller
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.utils.prng import SeededPRNG


def _memory_campaign(tmp_path, backend="qemu", **extra):
    settings = dict(benchmark="example", simulator_backend=backend, seed=7,
                    num_injections=40, timeout=5, fault_target="memory",
                    fault_model="single_bit_flip", memory_start=4096,
                    memory_end=8192, memory_access_size=1,
                    injection_mode="timer", max_instructions=100)
    settings.update(extra)
    path = tmp_path / f"campaign-{len(list(tmp_path.iterdir()))}.yaml"
    path.write_text(yaml.safe_dump(settings))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        campaign = MemoryCampaign(str(path))
    campaign.prng = SeededPRNG(seed=settings["seed"])
    campaign.fim_init_icount, campaign.total_instructions = 10, 100
    if not campaign.fault_plan.memory_random_fallback:
        campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()
    return campaign


def _bits(fault):
    return fault.bit_positions or [fault.bit_position]


# -- A63-30: a stated bit_width does not widen a memory fault ----------------

@pytest.mark.parametrize("backend", ["qemu", "gem5", "hardware"])
@pytest.mark.parametrize("size", [1, 4])
def test_a_wide_bit_width_draws_only_bits_of_the_access(tmp_path, backend, size):
    campaign = _memory_campaign(tmp_path, backend, bit_width=64, memory_access_size=size)
    faults = campaign.build_faultlist()
    assert all(0 <= b < 8 * size for f in faults for b in _bits(f)), \
        sorted({b for f in faults for b in _bits(f)})


def test_a_narrower_bit_width_still_narrows_the_memory_draw(tmp_path):
    campaign = _memory_campaign(tmp_path, bit_width=8, memory_access_size=4)
    assert max(b for f in campaign.build_faultlist() for b in _bits(f)) < 8


def test_the_loader_warning_says_what_a_wide_bit_width_does(tmp_path):
    from fim.utils.config import load_config
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict(
        benchmark="example", seed=7, num_injections=5, timeout=5,
        fault_target="memory", fault_model="single_bit_flip",
        memory_start=4096, memory_end=8192, memory_access_size=4, bit_width=64)))
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        load_config(str(path))
    text = " ".join(str(w.message) for w in seen if "bit_width" in str(w.message))
    assert text, "no bit_width warning"
    assert "dropped" not in text and "one-byte" not in text, text
    assert "0-31" in text and "memory_access_size" in text, text


def test_no_warning_when_bit_width_fits_the_access(tmp_path):
    from fim.utils.config import load_config
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict(
        benchmark="example", seed=7, num_injections=5, timeout=5,
        fault_target="memory", fault_model="single_bit_flip",
        memory_start=4096, memory_end=8192, memory_access_size=8, bit_width=64)))
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        load_config(str(path))
    assert not [w for w in seen if "bit_width" in str(w.message)]


# -- A63-28: the random-DRAM fallback writes the access, and a no-op fails ---

# -- A63-17: a generated gem5 memory faultlist replays -----------------------

def _write_faultlist(path, faults):
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "injection_id", "instruction_count", "target_type", "target_name",
            "bit_position", "bit_positions", "hit_instance"])
        writer.writeheader()
        for f in faults:
            writer.writerow({
                "injection_id": f.index + 1, "instruction_count": f.instruction_count,
                "target_type": f.target_type, "target_name": f.target_name,
                "bit_position": f.bit_position,
                "bit_positions": ";".join(map(str, f.bit_positions or [])),
                "hit_instance": f.hit_instance})


@pytest.mark.parametrize("multi", [1, 3])
def test_a_generated_gem5_memory_faultlist_replays(tmp_path, multi):
    drawn = _memory_campaign(tmp_path, "gem5", memory_access_size=4,
                             num_injections=8, multi_bit_count=multi).build_faultlist()
    assert max(b for f in drawn for b in _bits(f)) >= 8   # the case that was refused
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, drawn)
    replayed = _memory_campaign(tmp_path, "gem5", memory_access_size=4, num_injections=8,
                                multi_bit_count=multi,
                                faultlist_csv=str(csv_path)).build_faultlist()
    assert [f.to_dict() for f in replayed] == [f.to_dict() for f in drawn]


def test_a_replayed_bit_outside_the_access_is_refused_on_every_backend(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1000", 9)])
    for backend in ("qemu", "gem5"):
        with pytest.raises(CampaignSetupError, match=r"outside the 1-byte access"):
            _memory_campaign(tmp_path, backend, faultlist_csv=str(csv_path),
                             num_injections=1).build_faultlist()


# -- A63-40: a per-core slice holds whole accesses ---------------------------

# -- A63-16: one fault names each bit once -----------------------------------

def test_a_row_naming_a_bit_twice_is_refused():
    row = {"injection_id": "1", "instruction_count": "50", "target_type": "memory",
           "target_name": "0x1000", "bit_position": "3", "bit_positions": "3;3"}
    with pytest.raises(ValueError, match="more than once"):
        FaultSpec.from_csv_row(row, 8)
    row.update(target_type="register", target_name="a0")
    with pytest.raises(ValueError, match="more than once"):
        FaultSpec.from_csv_row(row, 8)


def test_a_faultlist_naming_a_bit_twice_does_not_load(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1000", 3, bit_positions=[3, 3])])
    with pytest.raises(CampaignSetupError, match="more than once"):
        _memory_campaign(tmp_path, faultlist_csv=str(csv_path),
                         num_injections=1).build_faultlist()


def test_the_qemu_injector_does_not_cancel_a_repeated_bit(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    from fim.core.fault_models import SingleBitFlip

    class Memory:
        data = bytearray(8192)

        def read_memory(self, address, size):
            return bytes(self.data[address:address + size])

        def write_memory(self, address, value, size):
            self.data[address:address + size] = value.to_bytes(size, "little")

    campaign = _memory_campaign(tmp_path)
    campaign.gdb = Memory()
    with pytest.raises(CampaignExecutionError, match="more than once"):
        campaign.inject_fault("0x1000", SingleBitFlip(seed=7), 3, bit_positions=[3, 3])
    with pytest.raises(CampaignExecutionError, match="outside the 1-byte access"):
        campaign.inject_fault("0x1000", SingleBitFlip(seed=7), 9)
    assert not any(campaign.gdb.data)


# -- gem5 packages: --fault-size is in hfim-sim-gem5 FAULT_SIZE_SINCE --------

