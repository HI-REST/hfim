# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Tests for fim.core.gem5_observable.

Covers the parse_state_dump path that converts FIMController's
state_dump.json (raw bytes) into ObservableState (parsed values).

resolve_observable_vars is harder to test without a real ELF; one integration
case is left for the live server to validate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fim.core.gem5_observable import parse_state_dump


def _write_dump(path: Path, vars_dict: dict) -> None:
    path.write_text(json.dumps({"variables": vars_dict}))


def test_parse_state_dump_missing_file_returns_none(tmp_path):
    """No state_dump.json -> None (caller treats as INFRA_FAILURE)."""
    assert parse_state_dump(str(tmp_path / "does_not_exist.json")) is None


def test_parse_state_dump_malformed_json_returns_none(tmp_path):
    """Corrupt JSON -> None, no exception leaks."""
    bad = tmp_path / "state_dump.json"
    bad.write_text("{not json")
    assert parse_state_dump(str(bad)) is None


def test_parse_state_dump_no_observable_outputs(tmp_path):
    """Without observable_outputs (no type hints), raw bytes pass through as `bytes`."""
    p = tmp_path / "state_dump.json"
    _write_dump(p, {
        "result": {"address": "0x80000000", "size": 4, "data": [1, 2, 3, 4]},
    })
    state = parse_state_dump(str(p))
    assert state is not None
    assert "result" in state.variables
    v = state.variables["result"]
    assert v.address == 0x80000000
    assert v.size == 4
    assert v.value == bytes([1, 2, 3, 4])  # _parse_value returns raw bytes when type unknown


def test_parse_state_dump_int_array(tmp_path):
    """int[N] type -> list of signed little-endian ints."""
    p = tmp_path / "state_dump.json"
    # 8 bytes = two 32-bit ints: 1 and 2 (little-endian)
    _write_dump(p, {
        "result": {"address": "0x80000118", "size": 8,
                   "data": [1, 0, 0, 0, 2, 0, 0, 0]},
    })
    obs = {"variables": [{"name": "result", "type": "int[2]"}]}
    state = parse_state_dump(str(p), obs)
    assert state.variables["result"].value == [1, 2]


def test_parse_state_dump_int64_array(tmp_path):
    """int64_t[N] type -> 8-byte chunks."""
    p = tmp_path / "state_dump.json"
    # 16 bytes = two 64-bit ints: 0 and 1 (first two fibonacci numbers)
    _write_dump(p, {
        "result": {"address": "0x80000118", "size": 16,
                   "data": [0]*8 + [1] + [0]*7},
    })
    obs = {"variables": [{"name": "result", "type": "int64_t[2]"}]}
    state = parse_state_dump(str(p), obs)
    assert state.variables["result"].value == [0, 1]


def test_parse_state_dump_address_int_form(tmp_path):
    """Address may be an int (not just a hex string) in the dump."""
    p = tmp_path / "state_dump.json"
    p.write_text(json.dumps({"variables": {
        "x": {"address": 0x80001000, "size": 4, "data": [0, 0, 0, 0]},
    }}))
    state = parse_state_dump(str(p))
    assert state.variables["x"].address == 0x80001000


def test_parse_state_dump_empty_variables(tmp_path):
    """{} variables -> empty ObservableState, not None."""
    p = tmp_path / "state_dump.json"
    p.write_text(json.dumps({"variables": {}}))
    state = parse_state_dump(str(p))
    assert state is not None
    assert state.variables == {}


def test_parse_state_dump_skips_bad_variable_keeps_others(tmp_path):
    """One malformed entry doesn't drop the whole dump."""
    p = tmp_path / "state_dump.json"
    p.write_text(json.dumps({"variables": {
        "good":  {"address": "0x80000000", "size": 4, "data": [0, 0, 0, 0]},
        "bad":   {"address": "not_hex", "size": 4, "data": [0, 0, 0, 0]},
    }}))
    state = parse_state_dump(str(p))
    assert "good" in state.variables
    assert "bad" not in state.variables
