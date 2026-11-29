# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Campaign lifecycle hooks unit tests.

One test per validation-matrix row, plus placeholder scope enforcement,
quoting, the coprocess protocol state machine (READY gating, violations,
write-timeout-as-death) exercised against real subprocesses, and parity.
"""
import os
import subprocess
import sys
import textwrap
import time

import pytest

from fim.core.lifecycle import (
    LifecycleConfigError, LifecycleAbort, CampaignCoprocess,
    validate_and_normalize, strip_for_fleet, resolve_cmd, scope_env,
    POINT_SCOPES)


class _Log:
    def __init__(self):
        self.warnings, self.infos = [], []
    def info(self, m, *a, **k): self.infos.append(m % a if a else m)
    def warning(self, m, *a, **k): self.warnings.append(m % a if a else m)
    def debug(self, *a, **k): pass
    def error(self, m, *a, **k): pass


def _v(cfg):
    log = _Log()
    validate_and_normalize(cfg, log)
    return cfg, log


# -- validation matrix ---------------------------------------------------

def test_typo_hook_point_aborts():
    with pytest.raises(LifecycleConfigError) as e:
        _v({'hooks': {'campain_start': 'echo hi'}})
    assert 'campain_start' in str(e.value) and 'valid points' in str(e.value)


def test_unknown_coprocess_scope_aborts():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campain': 'x'}})


def test_unknown_coprocess_option_aborts():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campaign': {'cmd': 'x', 'respawn': True}}})


def test_campaign_only_option_under_injection_aborts():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'injection': {'cmd': 'x', 'ready_timeout': 5}}})


def test_option_type_errors_abort():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campaign': {'cmd': 'x', 'ready_timeout': -5}}})
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campaign': {'cmd': 'x', 'ready_timeout': 'fast'}}})
    with pytest.raises(LifecycleConfigError):
        _v({'hooks': {'campaign_start': 'x'}, 'hook_timeout': 0})


def test_empty_cmd_is_noop_with_info():
    cfg, log = _v({'hooks': {'campaign_end': ''}})
    assert any('no-op' in i for i in log.infos)


def test_alias_and_new_key_conflict_aborts():
    with pytest.raises(LifecycleConfigError):
        _v({'serial_feeder_cmd': 'a', 'coprocess': {'injection': 'b'}})


def test_campaign_and_injection_coprocess_mutually_exclusive():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campaign': 'a', 'injection': 'b'}})
    with pytest.raises(LifecycleConfigError):
        _v({'serial_feeder_cmd': 'a', 'coprocess': {'campaign': 'b'}})


def test_injection_normalizes_into_feeder_slot():
    cfg, _ = _v({'coprocess': {'injection': 'python3 feeder.py --pty {pty}'}})
    assert cfg['serial_feeder_cmd'] == 'python3 feeder.py --pty {pty}'


def test_serial_feeder_cmd_alias_alone_logs_info():
    cfg, log = _v({'serial_feeder_cmd': 'python3 f.py'})
    assert any('deprecated alias' in i for i in log.infos)


# -- placeholder scope enforcement ---------------------------------------

def test_outcome_out_of_scope_at_campaign_start():
    with pytest.raises(LifecycleConfigError) as e:
        _v({'hooks': {'campaign_start': 'log {outcome}'}})
    assert '{outcome}' in str(e.value) and 'Available here' in str(e.value)


def test_outcome_valid_at_injection_end():
    _v({'hooks': {'injection_end': 'log {outcome} {injection_id}'}})


def test_injections_csv_only_at_campaign_end():
    _v({'hooks': {'campaign_end': 'cls {injections_csv} {golden_dir}'}})
    with pytest.raises(LifecycleConfigError):
        _v({'hooks': {'injection_start': 'x {injections_csv}'}})


def test_unknown_placeholder_aborts():
    with pytest.raises(LifecycleConfigError):
        _v({'hooks': {'campaign_start': 'x {timestmap}'}})


def test_pty_absent_from_campaign_coprocess_scope():
    with pytest.raises(LifecycleConfigError):
        _v({'coprocess': {'campaign': 'feeder --pty {pty}'}})
    _v({'coprocess': {'injection': 'feeder --pty {pty}'}})  # fine here


# -- quoting -------------------------------------------------------------

def test_resolve_shell_quotes_values():
    out = resolve_cmd('cp {elf} {campaign_outdir}',
                      {'elf': '/tmp/my elf.bin',
                       'campaign_outdir': "/tmp/x;rm -rf /"})
    assert "'/tmp/my elf.bin'" in out
    assert "'/tmp/x;rm -rf /'" in out


def test_scope_env_shape():
    env = scope_env({'campaign_id': 'c1', 'seed': 7})
    assert env == {'FIM_CAMPAIGN_ID': 'c1', 'FIM_SEED': '7'}


# -- fleet warn-and-ignore ----------------------------------------------

def test_fleet_strips_loudly():
    log = _Log()
    cfg = {'hooks': {'campaign_end': 'x'}, 'coprocess': {'campaign': 'y'},
           'seed': 1}
    # The configuration is read-only; the caller turns the lifecycle off
    # in its RunContext and gives the manager the HookSpec with the
    # lifecycle off.
    assert strip_for_fleet(cfg, log) is True
    assert any('IGNORED under fleet' in w for w in log.warnings)
    from fim.core.hook_view import hook_spec
    off = hook_spec(cfg).off()
    assert off.hooks == () and off.coprocess_campaign is None and off.stated == ()


def test_fleet_no_keys_silent():
    log = _Log()
    assert strip_for_fleet({'seed': 1}, log) is False
    assert not log.warnings


# -- parity --------------------------------------------------------------

def test_no_keys_no_changes():
    cfg = {'seed': 1, 'num_injections': 5}
    before = dict(cfg)
    _v(cfg)
    assert cfg == before


# -- coprocess protocol state machine (real subprocesses) ----------------

ECHO_COPROC = textwrap.dedent("""
    import sys
    for line in sys.stdin:
        line = line.strip()
        if line.startswith('INJECTION_START'):
            print('READY', flush=True)
        if line == 'CAMPAIGN_END':
            break
""")


def _spawn(script, ready_timeout=5, tmp_path=None):
    path = tmp_path / "coproc.py"
    path.write_text(script)
    c = CampaignCoprocess(f"{sys.executable} {path}", ready_timeout, _Log())
    c.start({}, str(tmp_path / "stderr.log"))
    return c


def test_protocol_ready_gating(tmp_path):
    c = _spawn(ECHO_COPROC, tmp_path=tmp_path)
    c.send_event("CAMPAIGN_START /tmp/out")
    c.send_event("INJECTION_START 1 /tmp/out/injections/0001 /dev/pts/9")
    assert c.await_ready() is True
    c.shutdown()
    assert not c.alive()


def test_protocol_violation_then_death(tmp_path):
    script = textwrap.dedent("""
        import sys
        for line in sys.stdin:
            if line.strip().startswith('INJECTION_START'):
                print('WAT', flush=True)
                print('WAT2', flush=True)
    """)
    c = _spawn(script, ready_timeout=2, tmp_path=tmp_path)
    c.send_event("INJECTION_START 1 /tmp/o /dev/pts/9")
    assert c.await_ready() is False          # first violation
    with pytest.raises(LifecycleAbort):      # second consecutive -> dead
        c.await_ready()
    c.shutdown()


def test_ready_timeout_returns_false(tmp_path):
    script = "import time\ntime.sleep(30)\n"
    c = _spawn(script, ready_timeout=1, tmp_path=tmp_path)
    c.send_event("INJECTION_START 1 /tmp/o /dev/pts/9")
    t0 = time.monotonic()
    assert c.await_ready() is False
    assert time.monotonic() - t0 < 5
    c.shutdown()


def test_dead_process_write_aborts(tmp_path):
    c = _spawn("pass\n", tmp_path=tmp_path)
    time.sleep(0.5)
    with pytest.raises(LifecycleAbort):
        c.send_event("INJECTION_START 1 /tmp/o p")
    c.shutdown()
