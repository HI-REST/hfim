# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit checks: checkpoint family validation matrix, anchor forms,
quiescence parameters. Which snapshot may be restored is the Checkpoint
Record's job (see tests/artifacts)."""
import pytest

from fim.core.checkpoint_policy import (
    CheckpointConfigError, parse_checkpoint_config, check_quiescence)


class _Elf:
    def __init__(self, symbols):
        self._s = symbols
    def get_symbol_address(self, name):
        return self._s[name]


class _Log:
    def __init__(self): self.warnings=[]
    def info(self,*a,**k): pass
    def warning(self,m,*a,**k): self.warnings.append(m % a if a else m)
    def debug(self,*a,**k): pass


ELF = _Elf({'fim_init': 0x80000034, 'main': 0x80000254})
BASE = {'injection_mode': 'breakpoint'}


def _p(extra, log=None):
    cfg = dict(BASE); cfg.update(extra)
    return parse_checkpoint_config(cfg, ELF, log or _Log())


# -- forms ---------------------------------------------------------------

def test_bare_symbol():
    c = _p({'checkpoint': {'anchor': 'fim_init'}})
    assert c == {'anchor_addr': 0x80000034, 'anchor_label': 'fim_init',
                 'recycle_every': 0}


def test_symbol_offset_form():
    c = _p({'checkpoint': {'anchor': {'symbol': 'main', 'offset': 0x50}}})
    assert c['anchor_addr'] == 0x800002a4 and c['anchor_label'] == 'main+0x50'


def test_hex_form_warns():
    log = _Log()
    c = _p({'checkpoint': {'anchor': '0x800002a4'}}, log)
    assert c['anchor_addr'] == 0x800002a4
    assert any('recompile' in w for w in log.warnings)


def test_typo_symbol_aborts():
    with pytest.raises(CheckpointConfigError):
        _p({'checkpoint': {'anchor': 'fim_innit'}})


def test_missing_anchor_aborts():
    with pytest.raises(CheckpointConfigError):
        _p({'checkpoint': {}})


def test_unknown_option_aborts():
    with pytest.raises(CheckpointConfigError):
        _p({'checkpoint': {'anchor': 'fim_init', 'auto': True}})


# -- validation matrix ---------------------------------------------------

def test_icount_mode_rejected():
    with pytest.raises(CheckpointConfigError):
        parse_checkpoint_config(
            {'injection_mode': 'icount', 'checkpoint': {'anchor': 'fim_init'}},
            ELF, _Log())


def test_timer_mode_rejected():
    with pytest.raises(CheckpointConfigError):
        parse_checkpoint_config(
            {'injection_mode': 'timer', 'checkpoint': {'anchor': 'fim_init'}},
            ELF, _Log())


def test_gem5_backend_rejected():
    with pytest.raises(CheckpointConfigError):
        _p({'simulator_backend': 'gem5', 'checkpoint': {'anchor': 'fim_init'}})


def test_soft_breakpoints_rejected():
    with pytest.raises(CheckpointConfigError):
        _p({'breakpoint_kind': 'soft', 'checkpoint': {'anchor': 'fim_init'}})


def test_alias_and_block_conflict():
    with pytest.raises(CheckpointConfigError):
        _p({'checkpoint_locations': ['main'],
            'checkpoint': {'anchor': 'fim_init'}})


def test_checkpoint_locations_alone_skips_family_parser():
    # checkpoint_locations list without a block: handled by the
    # checkpoint_locations path, the family parser stays out of it
    # (returns None)
    assert _p({'checkpoint_locations': ['main']}) is None


def test_restore_policy_v1_only():
    with pytest.raises(CheckpointConfigError):
        _p({'checkpoint': {'anchor': 'fim_init', 'restore': 'manual'}})


def test_recycle_every_types():
    assert _p({'checkpoint': {'anchor': 'fim_init',
                              'recycle_every': 5}})['recycle_every'] == 5
    for bad in (-1, 'often', True):
        with pytest.raises(CheckpointConfigError):
            _p({'checkpoint': {'anchor': 'fim_init', 'recycle_every': bad}})


def test_absent_block_is_none():
    assert parse_checkpoint_config({'injection_mode': 'timer'}, ELF, _Log()) is None


# -- quiescence ----------------------------------------------------------

class _Gdb:
    def __init__(self, lsr): self.lsr = lsr
    def read_memory(self, addr, size):
        assert addr == 0x10000005 and size == 1
        return bytes([self.lsr])


def test_quiescent_lsr_passes():
    check_quiescence(_Gdb(0x60), 'virt', _Log())  # THRE|TEMT set, DR clear


def test_rx_byte_fossil_aborts():
    with pytest.raises(CheckpointConfigError) as e:
        check_quiescence(_Gdb(0x61), 'virt', _Log())  # DR set
    assert 'Q1' in str(e.value) and 'contract' in str(e.value)


def test_tx_busy_aborts():
    with pytest.raises(CheckpointConfigError) as e:
        check_quiescence(_Gdb(0x00), 'virt', _Log())  # THRE clear
    assert 'Q2' in str(e.value)


def test_unknown_machine_is_refused():
    with pytest.raises(CheckpointConfigError, match="emulation.uart_lsr"):
        check_quiescence(_Gdb(0x60), 'weirdboard', _Log())


def test_declared_lsr_wins():
    class _At(_Gdb):
        def read_memory(self, addr, size):
            assert addr == 0x20000005 and size == 1
            return bytes([self.lsr])
    check_quiescence(_At(0x60), 'weirdboard', _Log(), 0x20000005)
    with pytest.raises(CheckpointConfigError, match="Q1"):
        check_quiescence(_At(0x61), 'virt', _Log(), 0x20000005)
