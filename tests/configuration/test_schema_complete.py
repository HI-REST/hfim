# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Schema is complete in both directions.

Forward: every Setting names a Consumer, a module that acts on it, or for a
Neutral one a Recorder; the schema refuses to import otherwise. Reverse:
every key the code reads from the campaign configuration is a Setting, an
alias, a Retired Key, a Run Fact or a field of a mapping-valued Setting, so
the loader never tells the user that nothing reads a key the code reads.
Environment: every variable the code reads is declared in the schema.
"""

import re
from pathlib import Path

import pytest

from fim.core.configuration import schema
from tests.configuration import inventory

ROOT = Path(__file__).resolve().parents[2]

# Environment reads through a name held in a variable are declared, with the
# reason, in the Key Schema (schema.READ_EXCEPTIONS).
INDIRECT_ENV = {(e.path, e.key) for e in schema.READ_EXCEPTIONS if e.kind == "env"}


def _declared_keys():
    keys = set(schema.ACCEPTED_KEYS) | set(schema.RUN_FACTS)
    for s in schema.SETTINGS:
        keys |= set(s.fields) | set(s.batch_aliases)
    keys |= {b.key.split(".")[-1] for b in schema.BOARD}
    return keys


def test_every_key_read_from_the_configuration_is_declared():
    declared = _declared_keys()
    stray = sorted({(f, key) for (f, kind, key) in inventory.scan()
                    if kind in ("key", "write") and not key.startswith("_")
                    and key not in declared})
    assert not stray, (
        "read from the configuration but not declared in the Key Schema "
        "(fim/core/configuration/schema.py): declare each as a Setting with its "
        f"Consumer, or remove the read: {stray}")


def test_every_environment_read_is_declared():
    stray = sorted({(f, key) for (f, kind, key) in inventory.scan()
                    if kind == "env" and schema.variable(key) is None
                    and (f, key) not in INDIRECT_ENV})
    assert not stray, (
        f"environment variable read but not declared in schema.VARIABLES: {stray}")


def test_the_indirect_environment_reads_are_still_there():
    found = {(f, key) for (f, kind, key) in inventory.scan() if kind == "env"}
    assert not INDIRECT_ENV - found, sorted(INDIRECT_ENV - found)


def test_every_setting_names_an_existing_consumer_module():
    for s in schema.SETTINGS:
        assert s.consumers or (s.group is schema.Group.NEUTRAL and s.recorders), s.key
        for module in s.consumers + s.recorders:
            assert (ROOT / module).is_file(), f"{s.key}: {module} does not exist"


def test_a_setting_without_a_consumer_refuses_to_import(monkeypatch):
    bare = schema.SETTINGS + (schema.Setting("x_bare", schema.Group.INJECTION_PLAN),)
    monkeypatch.setattr(schema, "SETTINGS", bare)
    with pytest.raises(ValueError, match="x_bare names no Consumer"):
        schema._check_table()


def _read_pattern(key: str):
    k = re.escape(key)
    return re.compile(r"""(\.get\(\s*|\[\s*)['"]%s['"]|[(\[,]\s*['"]%s['"]\s*[,)\]]|['"]%s['"]\s+in\s""" % (k, k, k))


# A probe (tests/artifacts/test_setting_reach.py) shows the value changing
# the Consumer's output. A Setting without one is held to a weaker bound:
# each named Consumer reads the key.
TEXT_CHECKED = sorted((s.key, m) for s in schema.SETTINGS if s.probe is None
                      for m in s.consumers)


@pytest.mark.parametrize("key,module", TEXT_CHECKED)
def test_a_consumer_without_a_probe_reads_the_key(key, module):
    assert _read_pattern(key).search((ROOT / module).read_text()), \
        f"{module} is named as a Consumer of {key} but does not read it"


# Modules that record, report or fingerprint settings. A non-Neutral Setting
# whose only named module is one of these changes nothing.
PASSIVE = ("fim/analysis/", "fim/utils/provenance.py", "fim/core/artifacts/",
           "fim/remote/preflight.py")


def test_recorded_is_not_consumed():
    passive_only = sorted(
        s.key for s in schema.SETTINGS
        if s.group is not schema.Group.NEUTRAL and s.consumers
        and all(m.startswith(PASSIVE) and m != "fim/core/artifacts/adapters/sdk.py"
                for m in s.consumers))
    assert not passive_only, passive_only


def test_the_loader_does_not_say_a_read_key_does_nothing(tmp_path, monkeypatch):
    """gem5_binary, inject_config and golden_config choose the gem5 binary
    and scripts, so the loader must not warn that nothing reads them."""
    import warnings
    import yaml
    from fim.utils.config import load_config
    monkeypatch.chdir(tmp_path)
    keys = {"gem5_binary": "/g/gem5.opt", "inject_config": "/c/fim_inject.py",
            "golden_config": "/c/fim_golden.py", "memory_size": "512MB", "max_ticks": 10,
            "dramsim3_ini": "a.ini", "nvmain_config": "a.config",
            "cache_ecc_policy_l1d": "secded", "check_bit_fault": True, "hook_timeout": 30,
            "mcpat": True, "mcpat_template": "t.xml", "mcpat_binary": "mcpat",
            "mcpat_translator": "x.py", "precise_stop_margin_i_know_it_is_broken": True}
    campaign = {"benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
                "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": 10,
                "simulator_backend": "gem5", **keys}
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(campaign))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loaded = load_config(str(tmp_path / "c.yaml"))
    said = [str(w.message) for w in caught if "unknown key" in str(w.message)]
    assert not said, said
    # Path Settings come back absolute under the repository root.
    assert all(loaded[k] == v or str(loaded[k]).endswith("/" + str(v).lstrip("/"))
               for k, v in keys.items())


def test_comparison_mode_has_a_value_domain(tmp_path, monkeypatch):
    import yaml
    from fim.utils.config import ConfigValidationError, load_config
    monkeypatch.chdir(tmp_path)
    base = {"benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
            "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": 10}
    for mode in ("strict", "normalized"):
        (tmp_path / "c.yaml").write_text(yaml.safe_dump({**base, "comparison_mode": mode}))
        assert load_config(str(tmp_path / "c.yaml"))["comparison_mode"] == mode
    (tmp_path / "c.yaml").write_text(yaml.safe_dump({**base, "comparison_mode": "exact"}))
    with pytest.raises(ConfigValidationError, match="comparison_mode must be one of"):
        load_config(str(tmp_path / "c.yaml"))


def test_xlen_defaults_to_the_elf_class(tmp_path):
    """The register width is the ELF's class unless xlen says otherwise;
    xlen does not change the build."""
    from fim.utils.register_width import elf_class_bits, register_xlen
    rv32 = tmp_path / "a.elf"
    rv32.write_bytes(b"\x7fELF\x01" + bytes(59))
    rv64 = tmp_path / "b.elf"
    rv64.write_bytes(b"\x7fELF\x02" + bytes(59))
    assert elf_class_bits(str(rv32)) == 32 and elf_class_bits(str(rv64)) == 64
    assert register_xlen(None, 32, None) == 32
    assert register_xlen(None, 64, None) == 64
    assert register_xlen(None, 32, "riscv64") == 64   # a stated arch is a statement
    assert register_xlen(32, 64, "riscv64") == 32
    assert register_xlen(None, None, "riscv32") == 32
    assert schema.BY_KEY["xlen"].group is schema.Group.EXECUTION_SETUP
