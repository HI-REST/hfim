# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The lifecycle View.

The lifecycle rules (hooks, hook_timeout, coprocess, and the coprocess.injection
-> serial_feeder_cmd normalisation) run in the Resolver from the configuration
package; LifecycleManager, the serial feeder, the golden and the campaign runner
act on a HookSpec and read no key. The behaviour is covered by
tests/test_lifecycle_hooks.py against real subprocesses.
"""
import dataclasses
import textwrap

from fim.core.configuration import schema
from fim.core.configuration.resolver import resolve
from fim.core.hook_view import HookSpec, hook_spec
from fim.core.lifecycle import LifecycleManager
from tests.configuration import inventory

CONSUMERS = ("fim/core/lifecycle.py", "fim/campaigns/serial_feeder.py")
BASE = ("benchmark: hello_world\nfault_model: single_bit_flip\nnum_injections: 2\n"
        "seed: 1\ntarget_types: [register]\nauto_registers: true\ntimeout: 10\n")
LIFECYCLE_KEYS = {"hooks", "hook_timeout", "coprocess", "_coprocess_campaign",
                  "serial_feeder_cmd"}


def test_the_lifecycle_consumers_read_no_key():
    rows = [r for r in inventory.scan() if r[0] in CONSUMERS
            and r[1] in ("key", "write", "alias")]
    assert not rows, rows


def test_the_runner_and_golden_read_no_lifecycle_key():
    rows = [r for r in inventory.scan()
            if r[0] in ("fim/scripts/run_campaign.py", "fim/scripts/run_golden.py",
                        "fim/campaigns/base_campaign.py")
            and r[2] in LIFECYCLE_KEYS]
    assert not rows, rows


def test_every_field_is_a_setting_or_derived():
    declared = set(schema.BY_KEY) | set(schema.RUN_FACTS) | {"feeder_cmd", "coprocess_campaign",
                                                              "stated"}
    assert {f.name for f in dataclasses.fields(HookSpec)} <= declared


def test_the_resolver_normalises_and_the_view_reads_it(tmp_path):
    (tmp_path / "fim.yaml").write_text(BASE + textwrap.dedent("""\
        hooks: {campaign_start: "echo {seed}"}
        hook_timeout: 5
        coprocess:
          campaign: {cmd: "feeder --out {campaign_outdir}", ready_timeout: 9}
        """))
    spec = hook_spec(resolve(tmp_path / "fim.yaml"))
    assert spec.hook("campaign_start") == "echo {seed}"
    assert spec.hook_timeout == 5
    assert spec.coprocess_campaign == {"cmd": "feeder --out {campaign_outdir}",
                                       "ready_timeout": 9}
    assert spec.stated == ("hooks", "coprocess")
    off = spec.off()
    assert off.hooks == () and off.coprocess_campaign is None and off.stated == ()


def test_coprocess_injection_becomes_the_feeder(tmp_path):
    (tmp_path / "fim.yaml").write_text(
        BASE + 'coprocess: {injection: "feed --pty {pty}"}\n')
    spec = hook_spec(resolve(tmp_path / "fim.yaml"))
    assert spec.feeder_cmd == "feed --pty {pty}"
    assert spec.coprocess_campaign is None


def test_the_manager_takes_a_spec_or_a_configuration(tmp_path):
    cfg = {"hook_timeout": 7, "hooks": {"campaign_end": "true"}}
    a = LifecycleManager(cfg, str(tmp_path))
    b = LifecycleManager(hook_spec(cfg), str(tmp_path))
    assert a.spec == b.spec and a.hook_timeout == 7
