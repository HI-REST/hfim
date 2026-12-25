# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""board.yaml hardware: section."""

import pytest

from fim.core.hardware_spec import HardwareSpecError, from_sections, hardware_spec


def _base():
    return {"debug": {"host": "127.0.0.1", "port": 3333, "threads": [1, 2, 3, 4], "cluster": 1}}


def test_full_section_parses(station):
    spec = hardware_spec({"board_spec": station["board"]})
    assert (spec.host, spec.port, spec.cluster, spec.threads) == ("127.0.0.1", 3333, 1, [1, 2, 3, 4])
    assert spec.halt == "group" and spec.soft_reset.run == "reset halt"
    assert spec.hard_reset.method == "command" and spec.hard_reset.settle_seconds == 1
    assert spec.golden_repeats == 3 and spec.station == "test-station"
    assert spec.thread_for(2) == 3


def test_campaign_overrides_board(station):
    spec = hardware_spec({"board_spec": station["board"],
                          "hardware": {"debug": {"port": 4444}, "golden_repeats": 1}})
    assert spec.port == 4444 and spec.threads == [1, 2, 3, 4] and spec.golden_repeats == 1


@pytest.mark.parametrize("mutate, key", [
    (lambda s: s.update(bogus=1), "hardware.bogus"),
    (lambda s: s["debug"].pop("port"), "hardware.debug.port"),
    (lambda s: s["debug"].update(halt="all"), "hardware.debug.halt"),
    (lambda s: s.update(load={"method": "command"}), "hardware.load.run"),
    (lambda s: s.update(reset={"soft": {"method": "command"}}), "hardware.reset.soft.run"),
    (lambda s: s.update(reset={"hard": {"method": "gdb", "run": "reset"}}), "hardware.reset.hard"),
    (lambda s: s.update(console={"kind": "serial"}), "hardware.console.device"),
    (lambda s: s.update(console={"kind": "tcp", "host": "h"}), "hardware.console.host"),
    (lambda s: (s["debug"].update(host="192.0.2.5"), s.update(probe={"managed": True})),
     "hardware.probe.managed"),
])
def test_errors_name_the_key(mutate, key):
    section = _base()
    mutate(section)
    with pytest.raises(HardwareSpecError, match=key.replace(".", r"\.")):
        from_sections(section)


def test_missing_section_is_refused():
    with pytest.raises(HardwareSpecError, match="hardware: section"):
        from_sections({})


def test_remote_host_is_not_managed_by_default():
    section = _base()
    section["debug"]["host"] = "pi-station.local"
    assert from_sections(section).probe_managed is False
    assert from_sections(_base()).probe_managed is True


def test_thread_for_out_of_range():
    with pytest.raises(HardwareSpecError, match="target_core 4"):
        from_sections(_base()).thread_for(4)


# --- the campaign ------------------------------------------------------

def _campaign(**over):
    return dict({"benchmark": "b", "simulator_backend": "hardware", "fault_target": "register",
                 "target_types": ["register"], "target_registers": ["t6"],
                 "fault_model": "single_bit_flip",
                 "num_injections": 1, "seed": 1, "timeout": 60}, **over)


def test_a_campaign_with_several_workers_is_refused():
    """A station is one board: refused when the campaign is validated, before
    the board is used."""
    from fim.utils.config import ConfigValidationError, validate_config
    for one in ({}, {"num_workers": 0}, {"num_workers": 1}):
        validate_config(_campaign(**one))
    with pytest.raises(ConfigValidationError, match="num_workers: 2 is not supported on hardware"):
        validate_config(_campaign(num_workers=2))
