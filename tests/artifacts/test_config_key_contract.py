# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every campaign key the loader accepts reaches something.

A key the loader accepts and nothing acts on is the worst kind of setting:
the campaign says one thing and runs another, and no error says so.
`build_optflag: O2` in a campaign built at -O1 for that reason, while the
Build Record said O2.

The sweep below takes every key the loader knows (KNOWN_CONFIG_KEYS, the
Key Classification, the loader's defaults, aliases and inert keys) and
holds each one to exactly one of:

  refused    INERT_KEYS: the loader warns that the key does nothing and
             drops it. Any key outside KNOWN_CONFIG_KEYS also warns.
  renamed    KEY_ALIASES, or a key the loader normalises into another
             (fault -> fault_target); checked by loading a real file.
  BUILD      reaches the Build Invocation: the arguments build.sh runs
             with, through the real SDK adapter, and the Build Record
             names that same command.
  QEMU       reaches the QEMU command line, through the real
             qemu_kwargs_from_config and QEMUController.
  READS      read by a module that acts on it. The module must contain a
             config read of the key, and must not be one that only records
             or reports settings (the Records, provenance, analysis):
             a key whose only reader records it changes nothing. A
             Neutral key is exempt from that rule, since recording it is
             its whole job.

A new key with none of these fails test_every_accepted_key_has_a_consumer.

The READS tier is static: a regex cannot tell a campaign's `cpu` from
`arch["cpu"]`. That is how `cpu`, `machine`, `soc` and `board` hid; the
keys whose consumer can be exercised in-process without a simulator are
therefore probed by behaviour (BUILD, QEMU), not by text.

The registry is the Key Schema: each Setting names its Consumers and, where
the Consumer's output can be built in-process, a probe
(fim/core/configuration/schema.py). The sweep, the per-module read check and
the BUILD and QEMU probes live in
tests/configuration/test_schema_complete.py and
tests/artifacts/test_setting_reach.py, generated from the schema. What stays
here are the behaviours of the loader and of the other files.
"""
import re
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.artifacts.classification import CONFIG_CLASSIFICATION, Group, classify
from fim.utils.config import (DEFAULTS, INERT_KEYS, KEY_ALIASES, KNOWN_CONFIG_KEYS,
                              ConfigValidationError, load_config)

ROOT = Path(__file__).resolve().parents[2]

ACCEPTED = (set(KNOWN_CONFIG_KEYS) | set(CONFIG_CLASSIFICATION) | set(DEFAULTS)
            | set(KEY_ALIASES) | set(INERT_KEYS))

# A value per inert key that the loader treats as meaningful (and so warns
# about). A new inert key needs one here.
INERT_TRIGGER: dict = {}

# Keys the loader turns into another key: (value, canonical key, value it
# gets, other settings the campaign needs to be valid with it).
MEMORY = {"target_types": ["memory"], "target_registers": None}
NORMALISED = {
    "fault": ("register", "fault_target", "register", {}),
    "section": (".bss", "memory_start", ".bss", MEMORY),
    "injection_timeout": (45, "timeout", 45, {}),
    "target_symbol": ("result", "target_variable", "result", MEMORY),
}

# Build Invocation probe values, from the Key Schema.
from fim.core.configuration import schema as _schema
BUILD = {s.key: s.probe[1:] for s in _schema.SETTINGS if s.probe and s.probe[0] == "build"}

QEMU_FIRMWARE = {
    "firmware_entry": "0x80200000", "sd_image_path": "sd.img",
    "guest_uart_serial": "guest-uart.txt",
}

REFUSED = set(INERT_KEYS)


def _read_pattern(key: str) -> "re.Pattern":
    k = re.escape(key)
    return re.compile(r"""(\.get\(\s*|\[\s*)['"]%s['"]|[(\[,]\s*['"]%s['"]\s*[,)\]]""" % (k, k))


# -- refused and renamed keys, through the real loader ---------------------------

CAMPAIGN = {
    "benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
    "target_registers": ["x10"], "fault_model": "single_bit_flip", "timeout": 10,
}


def _load(tmp_path: Path, **keys):
    path = tmp_path / "campaign.yaml"
    campaign = {k: v for k, v in {**CAMPAIGN, **keys}.items() if v is not None}
    path.write_text(yaml.safe_dump(campaign))
    return load_config(str(path))


def test_every_inert_key_has_a_trigger():
    assert set(INERT_TRIGGER) == set(INERT_KEYS)


@pytest.mark.parametrize("key", sorted(INERT_KEYS))
def test_an_inert_key_warns_and_is_dropped(tmp_path, monkeypatch, key):
    monkeypatch.chdir(tmp_path)
    with pytest.warns(UserWarning, match=rf"\b{key}\b.*(no effect|never)"):
        loaded = _load(tmp_path, **{key: INERT_TRIGGER[key]})
    assert key not in loaded


@pytest.mark.parametrize("key", sorted(NORMALISED))
def test_a_renamed_key_reaches_its_canonical_key(tmp_path, monkeypatch, key):
    monkeypatch.chdir(tmp_path)
    value, canonical, expected, needs = NORMALISED[key]
    loaded = _load(tmp_path, **needs, **{key: value})
    assert loaded[canonical] == expected


def test_an_unknown_key_is_refused(tmp_path, monkeypatch):
    """A key this core does not know asks
    for behaviour it will not give."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigValidationError, match="unknown key 'favourite_colour'"):
        _load(tmp_path, favourite_colour="blue")


def test_an_annotation_is_kept(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert _load(tmp_path, x_note="run for the paper")["x_note"] == "run for the paper"


def test_a_known_key_loads_without_a_warning(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _load(tmp_path, build_optflag="O2", qemu_machine="virt")


# -- BUILD: the Build Invocation ---------------------------------------------------

@pytest.fixture
def sdk(sdk):
    """The SDK repository, with an hfim-sdk that takes the Build Settings."""
    sdk.write_sdk("1.2.0")
    return sdk


def _invocation(sdk, **keys):
    sdk.campaign(**keys)
    svc = sdk.svc()
    lc = svc.loader.load(sdk.path())
    return list(svc.program.build_arguments(lc)), svc


def test_the_campaign_build_setting_overrides_an_included_one(sdk):
    sdk.write("campaigns/app/app.yaml", "build_optflag: O2\nbuild_runtime: newlib\n")
    args, _ = _invocation(sdk, include="app/app.yaml")
    assert args[args.index("--optflag") + 1] == "O2"
    assert args[args.index("--runtime") + 1] == "newlib"
    args, _ = _invocation(sdk, build_optflag="O3")
    assert args[args.index("--optflag") + 1] == "O3"
    assert args[args.index("--runtime") + 1] == "newlib"


def test_an_optflag_with_a_leading_dash_is_the_same_level(sdk):
    dashed, _ = _invocation(sdk, build_optflag="-O2")
    plain, _ = _invocation(sdk, build_optflag="O2")
    assert dashed == plain


def test_hfim_run_builds_with_the_campaign_settings(sdk):
    """Through `hfim run`'s own preparation: the SDK's build.sh is a real
    script here that writes down the arguments it got, and the ELF."""
    from fim.cli import _prepare_campaign
    log = sdk.tmp / "build-args.txt"
    script = sdk.sdk / "build.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"echo \"$@\" >> {log}\n"
        "mkdir -p \"$1/build\" && printf ELF > \"$1/build/app_riscv64.elf\"\n")
    sdk.write("campaigns/app/app.yaml", "build_optflag: O1\n")
    sdk.campaign(build_optflag="O2", build_runtime="newlib", include="app/app.yaml")
    assert _prepare_campaign(str(sdk.path()), build=True, golden=True, build_only=True) == 0
    ran = log.read_text().split()
    # The benchmark under the campaign's repository root,
    # wherever hfim run was started.
    assert Path(ran[0]) == (sdk.root / "benchmarks" / "app").resolve()
    assert ran[1:] == ["--arch", "riscv64", "--target", "qemu-bare",
                       "--optflag", "O2", "--runtime", "newlib",
                       "--startup", str(sdk.root / "startup" / "riscv64")]


def test_an_sdk_too_old_for_build_settings_refuses_the_build(sdk):
    """hfim-sdk 1.1 reads `--optflag O2` as two benchmark paths. A setting
    only the campaign states cannot reach its compiler, so the Build is
    refused. With no setting stated anywhere it builds as before, with only
    --arch and --target (the fim.yaml that SDK read is refused since 1.15)."""
    sdk.write_sdk("1.1.0")
    sdk.campaign(build_optflag="O2")
    plan = sdk.plan(allow_build=True, allow_golden=True)
    assert plan.refused
    assert "hfim-sdk 1.2 or later" in " ".join(a.line() for a in plan.actions)
    sdk.campaign(build_optflag=None)
    assert not sdk.plan(allow_build=True, allow_golden=True).refused
    args, _ = _invocation(sdk)
    assert args == ["--arch", "riscv64", "--target", "qemu-bare"]


def test_a_template_build_refuses_a_campaign_build_setting(real):
    real.campaign(build_optflag="O2")
    plan = real.plan(allow_build=True, allow_golden=True)
    assert plan.refused
    assert "build_optflag" in " ".join(a.line() for a in plan.actions)


def test_an_included_build_setting_refuses_a_template_build(real):
    real.write("campaigns/app/app.yaml", "build_runtime: zephyr\n")
    real.campaign(include="app/app.yaml")
    assert real.plan(allow_build=True, allow_golden=True).refused


# -- QEMU: the command line ---------------------------------------------------------

@pytest.fixture
def qemu_files(tmp_path):
    elf = tmp_path / "app.elf"
    elf.write_bytes(b"ELF")
    qemu = tmp_path / "qemu-system-riscv64"
    qemu.write_text("#!/bin/sh\n")
    qemu.chmod(0o755)
    (tmp_path / "fw.elf").write_bytes(b"FW")
    (tmp_path / "sd.img").write_bytes(b"SD")
    return tmp_path


def _qemu_command(files: Path, config):
    from fim.core.qemu_controller import QEMUController, qemu_kwargs_from_config
    controller = QEMUController(elf_path=str(files / "app.elf"),
                                qemu_binary=str(files / "qemu-system-riscv64"),
                                **qemu_kwargs_from_config(config, "virt", "rv64"))
    return controller._build_qemu_command()


def test_firmware_path_switches_the_boot(qemu_files):
    kernel = _qemu_command(qemu_files, {})
    firmware = _qemu_command(qemu_files, {"firmware_path": str(qemu_files / "fw.elf"),
                                          "firmware_entry": "0x80000000"})
    assert "-kernel" in kernel and "-kernel" not in firmware


@pytest.mark.parametrize("key", sorted(QEMU_FIRMWARE))
def test_a_firmware_boot_key_without_firmware_is_refused(tmp_path, monkeypatch, key):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigValidationError, match=f"{key} only appl"):
        _load(tmp_path, **{key: QEMU_FIRMWARE[key]})


def test_qemu_cpu_on_a_firmware_boot_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigValidationError, match="qemu_cpu has no effect on a firmware boot"):
        _load(tmp_path, firmware_path="fw.elf", firmware_entry="0x80000000",
              qemu_cpu="c906fdv")


# -- the other files a campaign is read with -----------------------------------------
#
# A key is not consumed because it is in KNOWN_CONFIG_KEYS: it is consumed
# when it is read FROM THE FILE it is written in. hfim.yaml and board.yaml
# have their own tables. A key written in any of them that
# nothing reads is refused, the same rule a campaign key gets.

from fim.core.artifacts.classification import (BOARD_CLASSIFICATION, BOARD_DESCRIPTIVE,
                                               BOARD_DESCRIPTIVE_SECTIONS,
                                               TEMPLATE_CLASSIFICATION)
from fim.utils.config import BUILD_SETTING_KEYS


def _repo(tmp_path: Path, campaign=None, template=None, board=None) -> Path:
    files = {
        "campaigns/c.yaml": {**CAMPAIGN, **(campaign or {})},
        "hfim.yaml": {"template": "t", "board": "board.yaml", **(template or {})},
        "board.yaml": board or {"cpu": {"clusters": 1}},
    }
    for rel, data in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(yaml.safe_dump({k: v for k, v in data.items() if v is not None}))
    return tmp_path / "campaigns" / "c.yaml"


def _load_warnings(path: Path):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        loaded = load_config(str(path))
    return loaded, [str(w.message) for w in caught]


def test_build_settings_are_one_list():
    from fim.core.artifacts.adapters.sdk import BUILD_SETTINGS
    assert set(BUILD_SETTINGS) == set(BUILD_SETTING_KEYS)


# hfim.yaml: the module that acts on each key. `version` and `description`
# describe the template and are read by no code.
TEMPLATE_READS = {
    "template": "fim/cli.py",
    # what `hfim setup`, doctor and the install commands read
    "simulator": "fim/core/configuration/template_pins.py",
    "sdk": "fim/core/configuration/template_pins.py",
    "probe": "fim/core/configuration/template_pins.py",   # setup, doctor
    "core": "fim/remote/preflight.py", "board": "fim/utils/board.py",
    "build": "fim/core/artifacts/adapters/config.py",
    "build_inputs": "fim/core/artifacts/adapters/template.py",
    "toolchain": "fim/core/artifacts/adapters/template.py",
    "startup": "fim/core/artifacts/adapters/sdk.py",
    "results_store": "fim/core/results_view.py",
}
TEMPLATE_DESCRIPTIVE = {"version", "description"}


def test_every_template_key_has_a_reader_or_describes():
    assert set(TEMPLATE_CLASSIFICATION) == set(TEMPLATE_READS) | TEMPLATE_DESCRIPTIVE


@pytest.mark.parametrize("key", sorted(TEMPLATE_READS))
def test_the_named_module_reads_the_template_key(key):
    assert _read_pattern(key).search((ROOT / TEMPLATE_READS[key]).read_text())


def test_an_unknown_key_in_hfim_yaml_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigValidationError, match="unknown key 'frobnicate' in .*hfim.yaml"):
        load_config(str(_repo(tmp_path, template={"frobnicate": 1})))


def test_results_store_in_hfim_yaml_is_the_store(tmp_path, monkeypatch):
    import argparse
    from fim.cli import _store
    monkeypatch.delenv("HFIM_RESULTS_STORE", raising=False)
    path = _repo(tmp_path, template={"results_store": f"file://{tmp_path}/archive"})
    store = _store(argparse.Namespace(store=None, campaign=str(path)))
    assert str(tmp_path / "archive") in str(getattr(store, "root", store.uri))


def _startup_campaign(sdk, block):
    sdk.template["startup"] = block
    sdk.write_template()
    sdk.write("startup/riscv64/start.S", "_start:\n")
    sdk.write("startup/riscv64/link.ld", "\n")
    return sdk.plan(allow_build=True, allow_golden=True)


def test_a_startup_block_that_matches_the_sdk_builds(sdk):
    plan = _startup_campaign(sdk, {"arch": "riscv64", "dir": "startup/riscv64",
                                   "start": "startup/riscv64/start.S",
                                   "linker": "startup/riscv64/link.ld",
                                   "build_target": "qemu-bare"})
    assert not plan.refused


def test_a_startup_block_the_sdk_would_not_follow_is_refused(sdk):
    plan = _startup_campaign(sdk, {"arch": "riscv64", "dir": "startup/c906"})
    assert plan.refused
    assert "startup.dir" in " ".join(a.line() for a in plan.actions)


# board.yaml: read properties (BOARD_CLASSIFICATION, the cache and hardware
# sections) and declared descriptions load quietly; anything else warns.

def test_a_read_or_descriptive_board_property_loads_quietly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    board = {"cpu": {"clusters": 1, "model": "C906"}, "emulation": {"exit_device": "none"},
             "cache": {"l1d": {"size": "32kB"}}, "tlb": {"entries": 64}, "board": {"name": "b"}}
    _, said = _load_warnings(_repo(tmp_path, board=board))
    assert not [m for m in said if "board.yaml" in m], said


@pytest.mark.parametrize("prop", ["emulation.timming", "cpu.clustrs", "frobnicate.x"])
def test_a_board_property_nothing_reads_is_refused(tmp_path, monkeypatch, prop):
    monkeypatch.chdir(tmp_path)
    section, key = prop.split(".")
    with pytest.raises(ConfigValidationError, match=f"{prop} is read by nothing"):
        load_config(str(_repo(tmp_path, board={"cpu": {"clusters": 1}, section: {key: 1}})))


def test_a_board_note_is_kept(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, said = _load_warnings(_repo(tmp_path, board={"cpu": {"clusters": 1, "x_vendor": "SiFive"},
                                                    "x_notes": {"rev": 2}}))
    assert not [m for m in said if "board.yaml" in m], said


def test_the_board_tables_do_not_overlap():
    assert not set(BOARD_CLASSIFICATION) & BOARD_DESCRIPTIVE
    assert not {p.split(".")[0] for p in BOARD_CLASSIFICATION} & BOARD_DESCRIPTIVE_SECTIONS
