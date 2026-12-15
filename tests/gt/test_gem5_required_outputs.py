# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Exercise the path from an ELF and a gem5 dump to the public verdict."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from elftools.elf.elffile import ELFFile

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.analysis.observable_state import ObservableState, ObservableStateError, StateCaptureError
from fim.core import gem5_observable as bridge
from fim.core.classifier_view import classifier_spec
from fim.scripts.run_campaign import CampaignRunner, CampaignRunnerError
from fim.utils.elf_parser import ELFParser

ELF = str(Path(__file__).parents[1] / "rb/fixtures/checksum_riscv64_a.elf")
CHECK = {"name": "checksum", "type": "uint32_t"}
WITNESS = {"name": "data", "record_at_injection": True, "compare": False}


def word(value=7):
    addr, size, _ = ELFParser(ELF).get_object_symbol("checksum")
    assert size == 4
    return {"address": hex(addr), "size": size, "data": list(value.to_bytes(size, "little"))}


def capture(path, outputs, values, **kwargs):
    dump = path / "state_dump.json"
    dump.write_text(json.dumps({"variables": values}))
    return bridge.parse_state_dump(str(dump), outputs, **kwargs)


def classify(path, golden, actual):
    golden.to_json(path / "observable_state.json")
    actual = ObservableState.from_dict(actual.to_dict())
    comparator = StateComparator(str(path))
    classifier = OutcomeClassifier(state_comparator=comparator)
    return classifier.classify(False, False, "", exit_code=0, observed_state=actual)


def test_compare_only_the_requested_result(tmp_path):
    outputs = {"variables": [CHECK, WITNESS]}
    addr = word()["address"]
    assert bridge.resolve_observable_vars(ELF, outputs) == f"checksum:{addr}:4"
    a = capture(tmp_path, outputs, {"checksum": word(), "data": word(11)})
    b = capture(tmp_path, outputs, {"checksum": word(), "data": word(12)})
    c = capture(tmp_path, outputs, {"checksum": word(8), "data": word(11)})
    assert list(a.variables) == ["checksum"]
    assert set(a.to_dict()) == {"variables", "memory_regions", "capture_timestamp"}
    assert classify(tmp_path, a, b) == Outcome.MASKED
    assert classify(tmp_path, a, c) == Outcome.SDC


def test_identical_partial_dumps_cannot_mask_an_absent_result(tmp_path):
    outputs = {"variables": [CHECK, {"name": "unavailable"}]}
    assert "unavailable" not in bridge.resolve_observable_vars(ELF, outputs)
    a = capture(tmp_path, outputs, {"checksum": word()})
    b = capture(tmp_path, outputs, {"checksum": word()})
    assert list(a.variables) == ["checksum"]
    assert classify(tmp_path, a, b) == Outcome.INFRASTRUCTURE_FAILURE
    with pytest.raises(StateCaptureError, match="unavailable"):
        bridge.require_complete(a, outputs)


@pytest.mark.parametrize("defect", ["absent", "bad_size", "short", "wrong_address",
                                     "wrong_extent", "empty", "no_address", "bad_byte"])
def test_any_unusable_required_capture_is_an_infrastructure_error(tmp_path, defect):
    outputs = {"variables": [CHECK]}
    layout = bridge.resolve_observable_vars(ELF, outputs)
    good = capture(tmp_path, outputs, {"checksum": word()}, layout=layout)
    broken = word()
    if defect == "bad_size":
        broken["size"] = -1
    elif defect == "short":
        broken["data"].pop()
    elif defect == "wrong_address":
        broken["address"] = hex(int(broken["address"], 16) + 1)
    elif defect == "wrong_extent":
        broken.update(size=2, data=[7, 0])
    elif defect == "empty":
        broken.update(size=0, data=[])
    elif defect == "no_address":
        del broken["address"]
    elif defect == "bad_byte":
        broken["data"][2] = 256
    values = {} if defect == "absent" else {"checksum": broken}
    bad = capture(tmp_path, outputs, values, layout=layout)
    for expected, actual in ((good, bad), (bad, good), (bad, bad)):
        assert classify(tmp_path, expected, actual) == Outcome.INFRASTRUCTURE_FAILURE


def test_named_region_is_compared_as_bytes_and_keeps_its_extent(tmp_path):
    region = {"name": "window", "address": "0x40000000", "size": 4}
    outputs = {"variables": [WITNESS], "memory_regions": [region]}
    layout = bridge.resolve_observable_vars(ELF, outputs)
    assert layout == "window:0x40000000:4"
    values = {"window": dict(region, data=[1, 2, 3, 4])}
    start = capture(tmp_path, outputs, values)
    assert not start.variables
    assert start.memory_regions["window"].data == bytes([1, 2, 3, 4])
    assert classify(tmp_path, start, start) == Outcome.MASKED
    values["window"]["data"][-1] += 1
    changed = capture(tmp_path, outputs, values)
    assert classify(tmp_path, start, changed) == Outcome.SDC
    values["window"]["address"] = "0x40000010"
    missing = capture(tmp_path, outputs, values)
    assert classify(tmp_path, start, missing) == Outcome.INFRASTRUCTURE_FAILURE


def test_reject_incomplete_or_stale_golden_even_without_capture_metadata(tmp_path):
    state = capture(tmp_path, None, {"checksum": word(), "data": word()})
    with pytest.raises(StateCaptureError, match="data"):
        bridge.require_complete(state, {"variables": [CHECK, WITNESS]})
    with pytest.raises(StateCaptureError, match="checksum"):
        bridge.require_complete(ObservableState(), {"variables": [CHECK]})
    with pytest.raises(StateCaptureError):
        bridge.require_complete(None, {"variables": [CHECK]})
    with pytest.raises(StateCaptureError):
        bridge.require_complete(ObservableState(), {"variables": [WITNESS]})


def test_real_elf_size_checked_even_without_a_declared_type(tmp_path):
    outputs = {"variables": [{"name": "data"}]}
    layout = bridge.resolve_observable_vars(ELF, outputs)
    name, address, size = layout.split(":")
    assert int(size) == 1024
    values = {name: {"address": address, "size": 4, "data": [0]*4}}
    short = capture(tmp_path, outputs, values, layout=layout)
    assert classify(tmp_path, short, short) == Outcome.INFRASTRUCTURE_FAILURE
    values[name].update(size=1024, data=[0]*1024)
    start = capture(tmp_path, outputs, values, layout=layout)
    values[name]["data"][-1] = 1
    end = capture(tmp_path, outputs, values, layout=layout)
    assert classify(tmp_path, start, end) == Outcome.SDC


@pytest.mark.parametrize("raw", ["[]", '{"variables":[]}', '{"variables":23}', 'null'])
def test_non_mapping_is_not_a_state(tmp_path, raw):
    dump = tmp_path / "state_dump.json"
    dump.write_text(raw)
    assert bridge.parse_state_dump(str(dump), {"variables": [CHECK]}) is None


@pytest.mark.parametrize("ty", ["uint64_t", "uint16_t", "const unsigned short[3]",
                                 "int8_t[2][4]", "double*", "unsigned int[0]"])
def test_incompatible_declared_extent_does_not_read_an_adjacent_object(tmp_path, ty):
    outputs = {"variables": [{"name": "checksum", "type": ty}]}
    with pytest.raises(StateCaptureError, match="checksum"):
        bridge.required_layout(ELF, outputs)
    state = capture(tmp_path, outputs, {"checksum": word()})
    assert classify(tmp_path, state, state) == Outcome.INFRASTRUCTURE_FAILURE


@pytest.mark.parametrize("defect", ["length", "shape", "scalar", "address", "name", "size"])
def test_reuse_checks_the_saved_shape_and_current_elf(tmp_path, defect):
    outputs = {"variables": [{"name": "checksum", "type": "const int8_t[2][2]"}]}
    layout = bridge.required_layout(ELF, outputs)
    state = capture(tmp_path, outputs, {"checksum": word()}, layout=layout)
    bridge.require_complete(state, outputs, layout=layout)
    record = state.to_dict()
    value = record["variables"]["checksum"]
    if defect == "length":
        value["value"][1].pop()
    elif defect == "shape":
        value["value"] = [7, 0, 0, 0]
    elif defect == "scalar":
        value["value"][1][1] = None
    elif defect == "address":
        value["address"] = "0x0"
    elif defect == "name":
        value["name"] = "other"
    elif defect == "size":
        value["size"] = 2
    with pytest.raises(StateCaptureError, match="checksum"):
        bridge.require_complete(ObservableState.from_dict(record), outputs, layout=layout)


def test_only_whole_elements_allowed_in_a_variable_length_array(tmp_path):
    outputs = {"variables": [{"name": "checksum", "type": "uint16_t[]"}]}
    good = capture(tmp_path, outputs, {"checksum": word()})
    bridge.require_complete(good, outputs)
    assert good.variables["checksum"].value == [7, 0]
    bad = capture(tmp_path, outputs, {"checksum": dict(word(), size=3, data=[7, 0, 0])})
    assert classify(tmp_path, bad, bad) == Outcome.INFRASTRUCTURE_FAILURE


def test_truncated_untyped_capture_cannot_be_reused(tmp_path):
    outputs = {"variables": [{"name": "checksum"}]}
    state = capture(tmp_path, outputs, {"checksum": word()}).to_dict()
    state["variables"]["checksum"]["value"].pop()
    with pytest.raises(StateCaptureError, match="checksum"):
        bridge.require_complete(ObservableState.from_dict(state), outputs)


@pytest.mark.parametrize("declaration", [None, "uint32_t[]", "uint32_t[256]"])
def test_zero_size_symbol_uses_the_entire_dwarf_array(tmp_path, declaration):
    # Change just the 64-bit st_size field in a copy of the real ELF.
    binary = bytearray(Path(ELF).read_bytes())
    with open(ELF, "rb") as stream:
        image = ELFFile(stream)
        assert image.elfclass == 64
        symbols = image.get_section_by_name(".symtab")
        index, = [i for i, symbol in enumerate(symbols.iter_symbols()) if symbol.name == "data"]
        pos = symbols["sh_offset"] + index * symbols["sh_entsize"] + 16
        binary[pos:pos+8] = bytes(8)
    elf = tmp_path / "unsized.elf"
    elf.write_bytes(binary)
    addr, size, is_data = ELFParser(str(elf)).get_object_symbol("data")
    assert size == 0 and is_data
    spec = {"name": "data"}
    if declaration:
        spec["type"] = declaration
    outputs = {"variables": [spec]}
    layout = bridge.required_layout(str(elf), outputs)
    assert layout == f"data:{addr:#x}:1024"
    dump = {"data": {"address": hex(addr), "size": 1024, "data": [0]*1024}}
    start = capture(tmp_path, outputs, dump, layout=layout)
    bridge.require_complete(start, outputs, layout=layout)
    dump["data"]["data"][-1] = 1
    end = capture(tmp_path, outputs, dump, layout=layout)
    assert classify(tmp_path, start, end) == Outcome.SDC
    for bad in ("uint32_t", "uint32_t[257]"):
        with pytest.raises(StateCaptureError, match="data"):
            bridge.required_layout(str(elf), {"variables": [dict(spec, type=bad)]})


@pytest.mark.parametrize("witnesses", [True, False])
def test_explicit_null_collections_keep_their_empty_meaning(witnesses):
    assert bridge.resolve_observable_vars(
        ELF, {"variables": [CHECK], "memory_regions": None}, include_witnesses=witnesses,
    ) == f"checksum:{word()['address']}:4"
    assert not bridge.resolve_observable_vars(
        ELF, {"variables": None, "memory_regions": None}, include_witnesses=witnesses,
    )


def test_code_is_not_a_variable():
    with pytest.raises(StateCaptureError, match="function"):
        bridge.required_layout(ELF, {"variables": [{"name": "main"}]})


def _read_golden(path, outputs, record):
    return _read_golden_text(path, outputs, json.dumps(record))


def _read_golden_text(path, outputs, text):
    # Exercise the same comparator and reuse gate as a real campaign.
    (path / "expected_output.txt").write_text("")
    (path / "observable_state.json").write_text(text)
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.config = {"benchmark": "checksum", "simulator_backend": "gem5",
                     "observable_outputs": outputs}
    runner.run_context = SimpleNamespace(golden_dir=str(path))
    runner.campaign = SimpleNamespace(elf_path=ELF)
    runner.logger = logging.getLogger(__name__)
    runner._load_golden_data()
    return runner.classifier


@pytest.mark.parametrize("bad", [4, True, [0, 0, 0, False], [0, 0, 0, 256], "0000", [-1]*4])
@pytest.mark.parametrize("region", [False, True])
def test_invalid_saved_bytes_never_reach_classification(tmp_path, bad, region):
    spec = {"name": "checksum"}
    if region:
        spec.update(address=word()["address"], size=4)
    collection, field = ("memory_regions", "data") if region else ("variables", "value")
    outputs = {collection: [spec]}
    state = capture(tmp_path, outputs, {"checksum": word()})
    record = state.to_dict()
    assert _read_golden(tmp_path, outputs, record)
    record[collection]["checksum"][field] = bad
    with pytest.raises(CampaignRunnerError, match="observable"):
        _read_golden(tmp_path, outputs, record)


@pytest.mark.parametrize(("ty", "bad"), [
    ("int8_t[2][2]", [[0, 0], [0, 128]]), ("uint32_t", -1), ("uint32_t", 1 << 32),
    ("int32_t", -(1 << 31) - 1), ("float", 1.0e120), ("uint32_t", True),
])
def test_reuse_rejects_impossible_saved_values(tmp_path, ty, bad):
    outputs = {"variables": [dict(CHECK, type=ty)]}
    record = capture(tmp_path, outputs, {"checksum": word()}).to_dict()
    assert _read_golden(tmp_path, outputs, record)
    record["variables"]["checksum"]["value"] = bad
    with pytest.raises(CampaignRunnerError, match="checksum"):
        _read_golden(tmp_path, outputs, record)


@pytest.mark.parametrize("bad", [-(1 << 63) - 1, 1 << 63])
def test_one_out_of_range_saved_array_member_invalidates_the_golden(tmp_path, bad):
    outputs = {"variables": [{"name": "data", "type": "int64_t[]"}]}
    _, addr, _ = bridge.required_layout(ELF, outputs).split(":")
    dump = {"data": {"address": addr, "size": 1024, "data": [0] * 1024}}
    record = capture(tmp_path, outputs, dump).to_dict()
    assert _read_golden(tmp_path, outputs, record)
    record["variables"]["data"]["value"][-1] = bad
    with pytest.raises(CampaignRunnerError, match="data"):
        _read_golden(tmp_path, outputs, record)


@pytest.mark.parametrize("token", ["1e400", "-1E+400", "1e-400", "-0.012E-398"])
@pytest.mark.parametrize("array", [False, True])
def test_out_of_range_number_tokens_never_become_golden_values(tmp_path, token, array):
    name, ty, size = ("data", "double[128]", 1024) if array else ("checksum", "float", 4)
    outputs = {"variables": [{"name": name, "type": ty}]}
    _, addr, _ = bridge.required_layout(ELF, outputs).split(":")
    dump = {name: {"address": addr, "size": size, "data": [0] * size}}
    record = capture(tmp_path, outputs, dump).to_dict()
    assert _read_golden(tmp_path, outputs, record)
    entry = record["variables"][name]
    if array:
        entry["value"][-1] = "TOKEN"
    else:
        entry["value"] = "TOKEN"
    text = json.dumps(record).replace('"TOKEN"', token)
    with pytest.raises(CampaignRunnerError, match="floating-point range"):
        _read_golden_text(tmp_path, outputs, text)
    with pytest.raises(ObservableStateError, match="floating-point range"):
        ObservableState.from_json(tmp_path / "observable_state.json")


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "-0.0e-400",
                                   "5e-324", "1.7976931348623157e308"])
def test_special_values_signed_zero_and_boundary_doubles_survive(tmp_path, token):
    outputs = {"variables": [{"name": "data", "type": "double[128]"}]}
    _, addr, _ = bridge.required_layout(ELF, outputs).split(":")
    dump = {"data": {"address": addr, "size": 1024, "data": [0] * 1024}}
    record = capture(tmp_path, outputs, dump).to_dict()
    record["variables"]["data"]["value"][-1] = "TOKEN"
    text = json.dumps(record).replace('"TOKEN"', token)
    classifier = _read_golden_text(tmp_path, outputs, text)
    actual = ObservableState.from_json(tmp_path / "observable_state.json")
    assert json.dumps(actual.variables["data"].value[-1]) == json.dumps(float(token))
    assert classifier.classify(False, False, "", exit_code=0, observed_state=actual) == Outcome.MASKED


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_output_names_fail_in_either_order(tmp_path, reverse):
    outputs = {"variables": [CHECK]}
    initial = capture(tmp_path, outputs, {"checksum": word()}).to_dict()
    def duplicate(one, two):
        first, second = (two, one) if reverse else (one, two)
        return ('{"variables":{"checksum":' + json.dumps(first)
                + ',"check\\u0073um":' + json.dumps(second) + '}}')

    path = tmp_path / "state_dump.json"
    path.write_text(duplicate(word(), word(8)))
    assert bridge.parse_state_dump(str(path), outputs) is None
    valid = initial["variables"]["checksum"]
    with pytest.raises(CampaignRunnerError, match="Duplicate observable field"):
        _read_golden_text(tmp_path, outputs, duplicate(valid, dict(valid, size=1)))


def test_nested_and_top_level_duplicates_refuse_the_whole_capture(tmp_path):
    path = tmp_path / "state_dump.json"
    for raw in ('{"variables":{},"variables":{}}',
                '{"variables":{"checksum":{"address":"0x10","size":1,"data":[0],"data":[1]}}}'):
        path.write_text(raw)
        assert bridge.parse_state_dump(str(path), {"variables": [CHECK]}) is None


@pytest.mark.parametrize("tolerance", [float("inf"), float("-inf"), float("nan"), -1, True])
def test_invalid_selected_tolerance_cannot_hide_a_difference(tmp_path, tolerance):
    outputs = {"comparison": "tolerance", "variables": [dict(CHECK, tolerance=tolerance)]}
    record = capture(tmp_path, outputs, {"checksum": word()}).to_dict()
    with pytest.raises(CampaignRunnerError, match="Invalid comparison tolerance"):
        _read_golden(tmp_path, outputs, record)


def test_witness_cannot_change_comparison_tolerance(tmp_path):
    selected = dict(CHECK, type="float", tolerance=0.01)
    witness = dict(selected, compare=False, tolerance=99)
    outputs = {"comparison": "tolerance", "variables": [selected, witness]}
    assert classifier_spec({"observable_outputs": outputs}).tolerances() == {"checksum": 0.01}
    start = capture(tmp_path, outputs, {"checksum": word(0x3f800000)})
    end = capture(tmp_path, outputs, {"checksum": word(0x40000000)})
    classifier = _read_golden(tmp_path, outputs, start.to_dict())
    assert classifier.classify(False, False, "", exit_code=0, observed_state=end) == Outcome.SDC


@pytest.mark.parametrize("tolerance", [float("inf"), float("-inf"), float("nan"), -1, True])
def test_direct_comparisons_reject_unusable_tolerances(tmp_path, tolerance):
    from fim.analysis.comparator import StateComparisonError

    outputs = {"variables": [dict(CHECK, type="float")]}
    first = capture(tmp_path, outputs, {"checksum": word(0x3f800000)})
    second = capture(tmp_path, outputs, {"checksum": word(0x41100000)})
    first.to_json(tmp_path / "observable_state.json")
    with pytest.raises(ValueError, match="tolerance"):
        StateComparator(str(tmp_path), tolerance=tolerance)
    with pytest.raises(ValueError, match="tolerance"):
        StateComparator(str(tmp_path), variable_tolerances={"checksum": tolerance})
    comparator = StateComparator(str(tmp_path))
    with pytest.raises(StateComparisonError, match="tolerance"):
        comparator.compare_state(second, tolerance=tolerance)
    with pytest.raises(ValueError, match="tolerance"):
        first.compare(second, variable_tolerances={"checksum": tolerance})
    assert comparator.compare_state(second, tolerance=0.1)[0] is False


def test_reuse_gate_checks_the_address_in_the_current_elf(tmp_path):
    outputs = {"variables": [CHECK]}
    record = capture(tmp_path, outputs, {"checksum": word()}).to_dict()
    assert _read_golden(tmp_path, outputs, record)
    record["variables"]["checksum"]["address"] = "0x50000000"
    with pytest.raises(CampaignRunnerError, match="checksum"):
        _read_golden(tmp_path, outputs, record)
