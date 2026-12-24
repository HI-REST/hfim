# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""No configuration read outside the Resolver.

Outside the configuration package, the loader and the View modules
(inventory.OWNERS), the code reads no configuration key, writes, copies or
walks no configuration, and reads no YAML file or environment variable,
except the reads the Key Schema declares with their reason
(schema.READ_EXCEPTIONS).
"""

import textwrap
from collections import Counter

from tests.configuration import inventory


def _fmt(rows):
    return "\n".join(f"  {f}  {k}  {key!r}  ({n:+d})" for (f, k, key), n in sorted(rows.items()))


def test_no_configuration_read_outside_the_resolver():
    grown, _ = inventory.compare(inventory.scan(), inventory.declared())
    assert not grown, (
        "configuration read outside the Resolver. Take the value "
        "from the resolved configuration's View instead of reading it here, or, if it is "
        "not configuration, declare it in schema.READ_EXCEPTIONS with the reason:\n"
        + _fmt(grown))


def test_every_declared_exception_is_still_read():
    _, shrunk = inventory.compare(inventory.scan(), inventory.declared())
    shrunk = {r: -n for r, n in shrunk.items()}
    assert not shrunk, (
        "schema.READ_EXCEPTIONS declares reads the code does not make; remove or "
        "correct them:\n" + _fmt(shrunk))


def test_every_exception_has_a_reason():
    from fim.core.configuration.schema import READ_EXCEPTIONS
    for e in READ_EXCEPTIONS:
        assert e.kind in ("env", "yaml") and len(e.reason) > 30, e
        assert not e.path.startswith(inventory.OWNERS), e


def test_no_setting_key_is_read_from_the_configuration_by_another_name():
    """The scan recognises the configuration by its receiver's name. A
    Setting key read on any other receiver is either a mapping that is not
    configuration (listed here, with what it is) or a configuration under
    another name, which must go through a View."""
    import ast
    from pathlib import Path
    from fim.core.configuration import schema
    keys = set(schema.BY_KEY)
    found = set()
    for path in sorted((inventory.REPO_ROOT / "fim").rglob("*.py")):
        rel = path.relative_to(inventory.REPO_ROOT).as_posix()
        if rel.startswith(inventory.OWNERS):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            recv, key = None, None
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("get", "pop", "setdefault") and node.args
                    and isinstance(node.args[0], ast.Constant)):
                recv, key = node.func.value, node.args[0].value
            elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
                recv, key = node.value, node.slice.value
            if key in keys:
                src = " ".join(ast.unparse(recv).split())
                if not inventory.CONFIG_RECEIVER.search(src) and "environ" not in src:
                    found.add((rel, src))
    assert found == NOT_CONFIGURATION, (sorted(found - NOT_CONFIGURATION),
                                        sorted(NOT_CONFIGURATION - found))


# Mappings that hold a Setting's name as a key but are not the configuration.
NOT_CONFIGURATION = {
    # campaign results and their metadata.json / provenance.json
    ("fim/analysis/burst_sdc.py", "m"), ("fim/analysis/burst_sdc.py", "metadata"),
    ("fim/analysis/ecc_quartet.py", "meta"), ("fim/analysis/reporter.py", "self.metadata"),
    ("fim/core/fim.py", "metadata"), ("fim/utils/elf_provenance.py", "info"),
    # a sampled campaign's metadata.json and provenance inputs, read to
    # combine campaigns, and the metadata it writes
    ("fim/analysis/sampling_report.py", "meta"),
    ("fim/analysis/sampling_report.py", "r['meta']"),
    ("fim/analysis/sampling_report.py", "provenance_inputs or {}"),
    ("fim/scripts/run_campaign.py", "metadata"),
    ("fim/analysis/consolidate.py", "inputs"), ("fim/analysis/consolidate.py", "bench"),
    ("fim/utils/provenance.py", "inputs"),
    # the artifacts section of provenance.json: the Golden a campaign is bound to
    ("fim/campaigns/golden_gate.py", "out"), ("fim/utils/provenance.py", "self._artifacts"),
    ("fim/utils/provenance.py", "manifest.get('artifacts') or {}"),
    # the parts of a simulator's or a probe's fingerprint
    ("fim/core/artifacts/adapters/simulator.py", "parts"),
    ("fim/utils/provenance.py", "benchmark"), ("fim/utils/provenance.py", "parameters"),
    ("fim/scripts/run_golden.py", "trace_data"), ("fim/core/injection_integrity.py", "report"),
    ("fim/core/artifacts/staleness.py", "plan.records"),
    # injection rows and the fault parameters handed to a simulator
    ("fim/campaigns/base_campaign.py", "d"), ("fim/campaigns/base_campaign.py", "data"),
    ("fim/campaigns/base_campaign.py", "row"), ("fim/campaigns/base_campaign.py", "_ultra_params"),
    ("fim/core/gem5_simulator.py", "fault_params"),
    # the RTL testbench's JSON result line (its `fault` is the fault it wrote)
    ("fim/core/rtl_protocol.py", "record"),
    # an RTL campaign's rtl_targets.json, the record of its draw (cache_lines drawn by)
    ("fim/analysis/rtl_report.py", "targets"),
    # package manifests and toolchain profiles (Machine Binding inputs)
    ("fim/campaigns/base_campaign.py", "_qsim.raw"), ("fim/campaigns/base_campaign.py", "arch"),
    ("fim/campaigns/register_campaign.py", "profile"), ("fim/cli.py", "data"),
    ("fim/core/simulator_manifest.py", "data"),
    # ... and an RTL package's machines.<board> entry (hfim-sim-rtl 0.9.0)
    ("fim/core/rtl_simulator.py", "entry"),
    # ... and the manifest of a package being installed, or of the
    # release a Server installs, read for the compilers it declares
    ("fim/install/simulators.py", "data"), ("fim/install/simulators.py", "manifest_data(path)"),
    ("fim/install/prebuilt.py", "data"),
    # ... and of a probe package being installed
    ("fim/install/probes.py", "data"),
    ("fim/provision/commands.py", "data"), ("fim/provision/forms/fake.py", "manifest"),
    ("fim/provision/hostdeps.py", "manifest or {}"),
    # what a campaign ran, for its Provenance and results.txt (a Run Fact)
    ("fim/analysis/results_txt.py", "ran"), ("fim/analysis/results_txt.py", "o"),
    # the Command Options a command assembles before resolution
    ("fim/cli.py", "options"), ("fim/scripts/run_golden.py", "options"),
    # the Build Settings once core has merged them (sdk.build_settings)
    ("fim/core/artifacts/adapters/sdk.py", "block"), ("fim/core/artifacts/adapters/sdk.py", "build_settings(lc)"),
    ("fim/core/artifacts/adapters/sdk.py", "stated"),
    # board.yaml's hardware: section
    ("fim/core/hardware_spec.py", "_board(board)"),
    # hfim.yaml, the Template Manifest (its keys are declared TemplateKeys)
    ("fim/remote/preflight.py", "template"),
    # a Server Entry's transport settings and the golden records listed remotely
    ("fim/remote/access/transports/command.py", "settings"),
    ("fim/remote/access/transports/command.py", "spec.settings"),
    ("fim/remote/access/transports/ssh_tunnel.py", "s"), ("fim/remote/commands.py", "g"),
    ("fim/remote/commands.py", "data"),
}


PLANTED = textwrap.dedent("""\
    import os, yaml

    def consumer(config, path):
        a = config.get("build_optflag", "O1")
        b = config["seed"]
        config["timeout"] = 3
        config.setdefault("gdb_port", 0)
        mine = dict(config)
        other = config.copy()
        raw = yaml.safe_load(open(path))
        env = os.environ.get("OPTFLAG")
        env2 = os.environ["HFIM_STARTUP"]
        manifest = {}.get("version")  # not configuration
        g = config.get
        spread = {**config, "x": 1}
        every = [k for k, v in config.items()]
        return a, b, mine, other, raw, env, env2, manifest, spread, every
    """)


def test_a_planted_read_of_every_kind_is_caught():
    rows = Counter(inventory.scan_source("fim/x.py", PLANTED))
    grown, _ = inventory.compare(rows, Counter())
    assert set(grown) == {
        ("fim/x.py", "key", "build_optflag"), ("fim/x.py", "key", "seed"),
        ("fim/x.py", "write", "timeout"), ("fim/x.py", "write", "gdb_port"),
        ("fim/x.py", "copy", "config"), ("fim/x.py", "yaml", ""),
        ("fim/x.py", "env", "OPTFLAG"), ("fim/x.py", "env", "HFIM_STARTUP"),
        ("fim/x.py", "alias", "config.get"), ("fim/x.py", "iter", "config"),
    }


def test_a_planted_module_in_a_tree_is_caught(tmp_path):
    (tmp_path / "fim" / "campaigns").mkdir(parents=True)
    (tmp_path / "fim" / "campaigns" / "new.py").write_text(PLANTED)
    (tmp_path / "fim" / "core" / "configuration").mkdir(parents=True)
    (tmp_path / "fim" / "core" / "configuration" / "resolver.py").write_text(PLANTED)
    found = inventory.scan(tmp_path)
    assert {f for f, _, _ in found} == {"fim/campaigns/new.py"}, "the Resolver may read"


def test_a_read_inside_an_f_string_is_counted():
    rows = Counter(inventory.scan_source("fim/x.py", 'def f(config):\n    return f"{config[\'seed\']!r}"\n'))
    assert rows[("fim/x.py", "key", "seed")] == 1


def test_moving_a_read_to_another_line_changes_nothing():
    moved = "\n\n\n" + PLANTED
    assert Counter(inventory.scan_source("fim/x.py", PLANTED)) == \
        Counter(inventory.scan_source("fim/x.py", moved))
