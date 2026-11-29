# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hardware View.

HardwareSimulatorController and its default GDB session act on a
HardwareView (and the typed `hardware:` section, hardware_spec) and read no
key. The behaviour is covered by tests/hardware, which drives the real
controller against a simulated board.
"""
import dataclasses

from fim.core.configuration import schema
from fim.core.hardware_view import HardwareView, hardware_view
from tests.configuration import inventory


def test_the_hardware_controller_reads_no_key():
    rows = [r for r in inventory.scan() if r[0] == "fim/core/hardware_simulator.py"
            and r[1] in ("key", "write", "alias")]
    assert not rows, rows


def test_every_field_is_a_setting_or_a_run_fact():
    declared = set(schema.BY_KEY) | set(schema.RUN_FACTS)
    assert {f.name for f in dataclasses.fields(HardwareView)} <= declared


def test_the_trigger_follows_the_mode_unless_stated():
    assert hardware_view({"injection_mode": "breakpoint"}).hardware_trigger is None
    assert hardware_view({"hardware_trigger": "time"}).hardware_trigger == "time"
    assert hardware_view({}).gdb_path == "gdb-multiarch"
