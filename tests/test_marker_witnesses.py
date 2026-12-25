# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit tests: injection-time witnesses.

Covers the precedence matrix (record_at_injection group/per-var, compare)
and the capture format. Live gates run in
the rig.
"""
from fim.campaigns.base_campaign import BaseCampaign


class _Log:
    def __init__(self):
        self.warnings = []
    def info(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def warning(self, msg, *a, **k):
        self.warnings.append(msg % a if a else msg)


class _Stub(BaseCampaign):
    def _select_injection_target(self):  # pragma: no cover
        raise NotImplementedError
    def inject_fault(self, *a, **k):  # pragma: no cover
        raise NotImplementedError


def _c(obs=None):
    c = object.__new__(_Stub)
    cfg = {}
    if obs is not None:
        cfg['observable_outputs'] = obs
    c.config = cfg
    c.logger = _Log()
    return c


V4 = [{'name': 'tau', 'type': 'float[4]'},
      {'name': 'posicion', 'type': 'float[4]'},
      {'name': 'target_position', 'type': 'float[4]'},
      {'name': 'loop_count', 'type': 'int'}]


def _names(c):
    return [w['name'] for w in c._injection_witnesses()]


def test_group_true_witnesses_all():
    c = _c({'record_at_injection': True, 'variables': V4})
    assert _names(c) == ['tau', 'posicion', 'target_position', 'loop_count']


def test_absent_everything_means_none():
    c = _c({'variables': V4})
    assert _names(c) == []
    assert not c.logger.warnings


def test_per_var_optout_same_key_name():
    vs = [dict(V4[0]), dict(V4[3])]
    vs[0]['record_at_injection'] = False
    c = _c({'record_at_injection': True, 'variables': vs})
    assert _names(c) == ['loop_count']


def test_all_optout_warns_empty():
    vs = [dict(v, record_at_injection=False) for v in V4]
    c = _c({'record_at_injection': True, 'variables': vs})
    assert _names(c) == []
    assert any('every variable opts out' in w for w in c.logger.warnings)


def test_compare_false_without_group_warns_no_effect():
    vs = [dict(V4[0], compare=False)]
    c = _c({'variables': vs})
    assert _names(c) == []
    assert any('no effect' in w for w in c.logger.warnings)


def test_dead_entry_warns():
    vs = [dict(V4[0], record_at_injection=False, compare=False)]
    c = _c({'record_at_injection': True, 'variables': vs})
    c._injection_witnesses()
    assert any('dead entry' in w for w in c.logger.warnings)


def test_duplicate_names_in_list_dedup_warn():
    vs = V4 + [dict(V4[0])]
    c = _c({'record_at_injection': True, 'variables': vs})
    assert _names(c).count('tau') == 1
    assert any('duplicate' in w for w in c.logger.warnings)


def test_cache_stable():
    c = _c({'record_at_injection': True, 'variables': V4})
    assert c._injection_witnesses() is c._injection_witnesses()


def test_compare_false_variable_is_still_witnessed():
    vs = [dict(V4[3], compare=False)]
    c = _c({'record_at_injection': True, 'variables': vs})
    assert _names(c) == ['loop_count']


# -- every mode records, not just breakpoint -----------------------------

def test_all_injection_modes_record_witnesses(tmp_path):
    """A witness set is read back in every injection mode, not only
    breakpoint: the machine is halted at the injection point in every mode,
    so every mode writes a row."""
    import fim.campaigns.base_campaign as bc

    for mode in ('breakpoint', 'icount', 'timer', 'stepi'):
        c = object.__new__(_Stub)
        c.config = {'injection_mode': mode,
                    'observable_outputs': {'record_at_injection': True,
                                           'variables': [{'name': 'tau'}]}}
        c.logger = _Log()
        recorded = []
        c._record_marker_readback = lambda pc, hit: recorded.append((pc, hit))
        c._stopped_pc = lambda: 0xdead
        for attr in ('_execute_to_injection_point_breakpoint',
                     '_execute_to_injection_point_icount',
                     '_execute_to_injection_point_timer',
                     '_execute_to_injection_point_stepi'):
            setattr(c, attr, lambda *a, **k: None)

        bc.BaseCampaign._execute_to_injection_point(c, 100, 0)
        assert recorded, f"{mode} recorded nothing"

    # breakpoint passes the target through as the PC; the others read it
    assert recorded[-1][0] == 0xdead


def test_stopped_pc_degrades_to_zero_when_unreadable():
    """A witness row is worth less than the injection: a PC that cannot be
    read writes 0 rather than killing the run."""
    c = object.__new__(_Stub)
    c.logger = _Log()

    class _Gdb:
        def get_pc(self):
            raise RuntimeError("target not halted")
    c.gdb = _Gdb()
    assert c._stopped_pc() == 0


def test_per_variable_opt_in_without_group():
    c = _c({'variables': [V4[0], dict(V4[3], record_at_injection=True, compare=False)]})
    assert _names(c) == ['loop_count']
    assert not c.logger.warnings


def test_parallel_readback_has_one_header_and_identifies_errors(tmp_path):
    import csv
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    def record(index):
        c = _c({'record_at_injection': True, 'variables': [V4[3], V4[0]]})
        c.output_dir = tmp_path
        c._row_injection_id = index
        c.elf_parser = SimpleNamespace(get_object_symbol={'loop_count': (16, 4, True)}.__getitem__)
        c.gdb = SimpleNamespace(read_memory=lambda addr, size: index.to_bytes(size, 'little'))
        c._record_marker_readback(123, 1)

    path = tmp_path / 'marker_readback.csv'
    path.touch()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(1, 21)))
    with path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 40
    assert sorted((int(r['injection_id']), r['symbol'], r['value'], r['typed_value'] == 'error')
                  for r in rows) == sorted(
        row for i in range(1, 21) for row in [(i, 'loop_count', str(i), False), (i, 'tau', '', True)])
