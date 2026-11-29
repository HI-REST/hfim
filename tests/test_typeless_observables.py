# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit gates: typeless observables (tiered resolution).

Tier B (symtab bytes) is the verdict authority; DWARF renders; declared
type is a contract that must agree with the ELF. One test per case-matrix
row that is expressible without a simulator; live gates run in the rig.
"""
import json
import pytest

from fim.analysis.observable_state import (
    ObservableState, VariableValue, StateCaptureError, StateComparisonError)


class _Gdb:
    def __init__(self, mem):
        self.mem = mem
    def read_memory(self, addr, size):
        return self.mem[addr:addr + size]


class _Elf:
    def __init__(self, symbols=None, dwarf=None):
        self._symbols = symbols or {}   # name -> (addr, st_size)
        self._dwarf = dwarf or {}       # name -> {address, size, type}
    def get_object_symbol(self, name):
        a, sz = self._symbols[name]
        return a, sz, True
    def get_symbol_address(self, name):
        return self._symbols[name][0]
    def get_variable_info(self, name):
        return dict(self._dwarf[name])


MEM = bytes(range(256))


def _cap(specs, symbols=None, dwarf=None, mem=MEM):
    return ObservableState.capture(_Gdb(mem), _Elf(symbols, dwarf),
                                   variable_specs=specs)


# -- Tier B: untyped, size from symtab, raw bytes --

def test_untyped_int4_reads_st_size_bytes():
    st = _cap([{'name': 'x'}], symbols={'x': (16, 4)})
    v = st.variables['x']
    assert v.value == MEM[16:20] and v.size == 4 and v.type is None


def test_untyped_array16_full_extent():
    st = _cap([{'name': 'tau'}], symbols={'tau': (32, 16)})
    assert st.variables['tau'].value == MEM[32:48]


def test_untyped_no_dwarf_no_type_zero_size_raises():
    # zero-size symbol, nothing else: the size is unknowable, and a skipped
    # observable would silently drop out of the comparison
    with pytest.raises(StateCaptureError, match="Cannot determine size"):
        _cap([{'name': 'z'}], symbols={'z': (8, 0)})


# -- Tier D: DWARF renders when present, st_size still wins for size --

def test_dwarf_type_renders_untyped_var():
    st = _cap([{'name': 'f'}], symbols={'f': (0, 4)},
              dwarf={'f': {'address': 0, 'size': 4, 'type': 'float'}})
    v = st.variables['f']
    assert isinstance(v.value, float) and v.type == 'float'


def test_dwarf_element_size_quirk_st_size_wins():
    # DWARF reports element size 8 for a 512-byte array: symtab wins
    st = _cap([{'name': 'big'}], symbols={'big': (0, 64)},
              dwarf={'big': {'address': 0, 'size': 8, 'type': 'unsigned long[8]'}})
    v = st.variables['big']
    assert v.size == 64 and len(v.value) == 8  # 64 bytes / 8 per elem


# -- Tier T: declared type is a contract --

def test_declared_type_agreeing_renders():
    st = _cap([{'name': 'tau', 'type': 'float[4]'}], symbols={'tau': (32, 16)})
    v = st.variables['tau']
    assert v.type == 'float[4]' and isinstance(v.value, list) and len(v.value) == 4


def test_declared_size_mismatch_raises():
    # declared float[4]=16B vs ELF 24B: the type contract is violated and
    # capture aborts instead of dropping the variable
    with pytest.raises(StateCaptureError, match="stale config or wrong type"):
        _cap([{'name': 'tau', 'type': 'float[4]'}], symbols={'tau': (32, 24)})


def test_declared_type_provides_size_when_symtab_lacks():
    st = _cap([{'name': 'lbl', 'type': 'int'}], symbols={'lbl': (4, 0)})
    assert st.variables['lbl'].size == 4


# -- comparison: bytes verdict path --

def _vv(name, value, type_=None, size=None):
    return VariableValue(name=name, address=0,
                         size=size or (len(value) if isinstance(value, bytes) else 4),
                         value=value, type=type_)


def _state(*vvs):
    return ObservableState(variables={v.name: v for v in vvs},
                           memory_regions={}, capture_timestamp=0.0)


def test_untyped_identical_bytes_match():
    a = _state(_vv('x', b'\x01\x02\x03\x04'))
    b = _state(_vv('x', b'\x01\x02\x03\x04'))
    match, diffs = a.compare(b)
    assert match and not diffs


def test_untyped_flipped_byte_is_one_value_diff_not_length():
    # permanent regression for the 2026-06 false-100%-SDC incident class
    a = _state(_vv('x', b'\x01\x02\x03\x04'))
    b = _state(_vv('x', b'\x01\x02\x83\x04'))
    match, diffs = a.compare(b)
    assert not match and len(diffs) == 1
    assert diffs[0].diff_type == 'value'
    assert diffs[0].expected == '01020304' and diffs[0].actual == '01028304'


def test_tolerance_on_bytes_raises_clearly():
    a = _state(_vv('x', b'\x01\x02'))
    b = _state(_vv('x', b'\x01\x03'))
    with pytest.raises(StateComparisonError):
        a.compare(b, tolerance=0.01)


def test_mixed_representation_raises_not_false_sdc():
    a = _state(_vv('x', [1.0, 2.0], type_='float[2]', size=8))
    b = _state(_vv('x', b'\x00' * 8))
    with pytest.raises(StateComparisonError):
        a.compare(b)


# -- JSON round trip for bytes values (golden persistence) --

def test_bytes_value_json_round_trip():
    v = _vv('x', b'\xde\xad\xbe\xef')
    d = json.loads(json.dumps(v.to_dict()))
    back = VariableValue.from_dict(d)
    assert back.value == b'\xde\xad\xbe\xef' and isinstance(back.value, bytes)


def test_typed_value_round_trip_unchanged():
    v = _vv('x', [1, 2, 3], type_='int[3]', size=12)
    d = json.loads(json.dumps(v.to_dict()))
    assert VariableValue.from_dict(d).value == [1, 2, 3]
