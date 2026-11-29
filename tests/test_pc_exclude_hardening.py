# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit gates: injection_pc_exclude edge semantics.

One test per interaction between the exclude list and the injection modes,
plus the user-error catalog. Pure logic, fake ELF/logger; live gates run in the rig.
"""
import pytest

from fim.campaigns.base_campaign import (
    BaseCampaign, CampaignSetupError, CampaignExecutionError)
from fim.utils.prng import SeededPRNG


class _FakeElf:
    def __init__(self, symbols=None, sizes=None):
        self._symbols = symbols or {}
        self._sizes = sizes or {}

    def get_symbol_address(self, name):
        return self._symbols[name]

    def get_object_symbol(self, name):
        return self._symbols[name], self._sizes.get(name, 0), True


class _Log:
    def __init__(self):
        self.warnings, self.infos = [], []
    def info(self, msg, *a, **k): self.infos.append(msg % a if a else msg)
    def warning(self, msg, *a, **k): self.warnings.append(msg % a if a else msg)
    def debug(self, *a, **k): pass


class _Stub(BaseCampaign):
    def _select_injection_target(self):  # pragma: no cover
        raise NotImplementedError
    def inject_fault(self, *a, **k):  # pragma: no cover
        raise NotImplementedError


def _c(config, symbols=None, sizes=None):
    c = object.__new__(_Stub)
    c.config = config
    c.elf_parser = _FakeElf(symbols, sizes)
    c.logger = _Log()
    return c


# -- whole-function convenience form --

def test_whole_function_form_uses_st_size():
    c = _c({'injection_pc_exclude': [{'symbol': 'uart_getc'}]},
           symbols={'uart_getc': 0x800001ba}, sizes={'uart_getc': 22})
    assert c._injection_pc_exclusions() == [(0x800001ba, 0x800001ba + 21)]


def test_whole_function_zero_size_aborts():
    c = _c({'injection_pc_exclude': [{'symbol': 'asm_label'}]},
           symbols={'asm_label': 0x80000000}, sizes={'asm_label': 0})
    with pytest.raises(CampaignSetupError):
        c._injection_pc_exclusions()


def test_typo_symbol_aborts_not_warns():
    c = _c({'injection_pc_exclude': [{'symbol': 'uart_getcc'}]},
           symbols={'uart_getc': 0x800001ba})
    with pytest.raises(CampaignSetupError):
        c._injection_pc_exclusions()


def test_offset_past_symbol_end_warns_but_keeps():
    c = _c({'injection_pc_exclude': [
              {'symbol': 'uart_getc', 'offset_start': 4, 'offset_end': 0x40}]},
           symbols={'uart_getc': 0x800001ba}, sizes={'uart_getc': 22})
    assert c._injection_pc_exclusions() == [(0x800001be, 0x800001fa)]
    assert any('past the end' in w for w in c.logger.warnings)


# -- overlap / duplicates: union, order-independent --

def test_overlapping_ranges_union():
    hits = {0x10: 5, 0x20: 5, 0x30: 5, 0x40: 5}
    c = _c({'injection_pc_exclude': ['0x10-0x28', '0x20-0x30'],
            'injection_mode': 'breakpoint'})
    c.window_hits = hits
    c.prng = SeededPRNG(1)
    for _ in range(50):
        assert c._select_injection_address() == 0x40


# -- explicit PC wins + warns --

def test_fixed_pc_inside_exclusion_wins_and_warns():
    c = _c({'injection_pc_exclude': ['0x800001be-0x800001c4'],
            'inject_at_addr': '0x800001c0', 'injection_mode': 'breakpoint'})
    c.window_hits = {}
    addr = c._select_injection_address()
    assert addr == 0x800001c0
    assert any('take precedence' in w for w in c.logger.warnings)


def test_fixed_pc_outside_exclusion_no_warn():
    c = _c({'injection_pc_exclude': ['0x800001be-0x800001c4'],
            'inject_at_addr': '0x80000300', 'injection_mode': 'breakpoint'})
    c.window_hits = {}
    assert c._select_injection_address() == 0x80000300
    assert not c.logger.warnings


# -- scope warnings --

def _scope(cfg):
    c = _c(cfg)
    c._warn_pc_exclude_scope()
    return c.logger


def test_icount_mode_warns_no_effect():
    log = _scope({'injection_pc_exclude': ['0x10-0x20'],
                  'injection_mode': 'icount'})
    assert any('NO effect in injection_mode=icount' in w for w in log.warnings)


def test_gem5_backend_warns():
    log = _scope({'injection_pc_exclude': ['0x10-0x20'],
                  'injection_mode': 'breakpoint',
                  'simulator_backend': 'gem5'})
    assert any('gem5' in w for w in log.warnings)


def test_replay_gets_info_note():
    log = _scope({'injection_pc_exclude': ['0x10-0x20'],
                  'injection_mode': 'breakpoint',
                  'faultlist_csv': '/tmp/x.csv'})
    assert any('authoritative' in i for i in log.infos)


def test_no_key_no_noise():
    log = _scope({'injection_mode': 'icount'})
    assert not log.warnings and not log.infos


# -- retry redraw re-applies the filter (pins the existing behavior) --

def test_redraw_still_filtered():
    hits = {0x800001be: 1000, 0x80000400: 10}
    c = _c({'injection_pc_exclude': ['0x800001be-0x800001c4'],
            'injection_mode': 'breakpoint'})
    c.window_hits = hits
    c.prng = SeededPRNG(7)
    for _ in range(100):  # every draw, including any retry redraw path
        assert c._select_injection_address() == 0x80000400


# -- batch leakage guard: exclusions are per-config-object --

def test_exclusions_do_not_leak_between_campaigns():
    a = _c({'injection_pc_exclude': ['0x10-0x20']})
    b = _c({})
    assert a._injection_pc_exclusions() == [(0x10, 0x20)]
    assert b._injection_pc_exclusions() == []


# -- forms: mixed and empty --

def test_mixed_forms_fine():
    c = _c({'injection_pc_exclude': [
              '0x1000-0x1010',
              {'symbol': 'f', 'offset_start': 0, 'offset_end': 4}]},
           symbols={'f': 0x2000}, sizes={'f': 8})
    assert c._injection_pc_exclusions() == [(0x1000, 0x1010), (0x2000, 0x2004)]


def test_empty_list_equals_absent():
    assert _c({'injection_pc_exclude': []})._injection_pc_exclusions() == []
