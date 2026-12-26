# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Schema: the one table of every configuration key.

Every key a Configuration Source may state is declared here once, with its
group (the Key Classification), its type and value domain, its default,
the Sources that may state it and the rules that apply to it. The loader's
accepted keys, defaults, required keys, aliases, Retired Keys, boolean and
integer keys, Build Settings, firmware-boot keys and fault-family keys, the Key Classification
of campaign, board and template keys, and the environment Inputs are
projections of this table (the `*_KEYS`, `DEFAULTS`, ... names at the
bottom), never lists kept by hand. tests/configuration/test_schema.py checks
each projection.

Only the standard library is imported here: the loader imports this module
while fim.core may still be initialising.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Tuple


# Raised when a Setting changes meaning or the table changes shape, so a
# resolved.json from another schema is refused rather than misread.
SCHEMA_VERSION = 1


class Group(str, Enum):
    """Which Record a change of a Setting reaches."""
    PROGRAM = "program"
    BUILD_OUTPUT = "build_output"
    EXECUTION_SETUP = "execution_setup"
    CHECKPOINT = "checkpoint"
    INJECTION_PLAN = "injection_plan"
    NEUTRAL = "neutral"


class Source(str, Enum):
    """Where a value may come from."""
    COMMAND_OPTION = "command option"
    OPERATOR_OVERRIDE = "operator override"
    BATCH_ENTRY = "batch entry"
    BATCH_DEFAULTS = "batch defaults"
    BATCH_SHARED = "batch shared"
    CAMPAIGN = "campaign file"
    # A YAML file under campaigns/ that a campaign names under `include:`.
    # It fills only the Settings the file above it left unset.
    INCLUDED_FILE = "included file"
    TEMPLATE_MANIFEST = "template manifest"
    BOARD = "board description"


# The Sources of a campaign Setting unless it declares others: the campaign
# file, the three batch layers that expand into one, and the files a
# campaign includes.
CAMPAIGN_SOURCES = (Source.BATCH_ENTRY, Source.BATCH_DEFAULTS, Source.BATCH_SHARED,
                    Source.CAMPAIGN, Source.INCLUDED_FILE)

# `include:` names other YAML files under campaigns/ whose keys fill the
# ones a file leaves unset. It is a directive of the file, not a
# Setting: it never reaches a Resolved Configuration.
INCLUDE_KEY = "include"

_NO_DEFAULT = object()


@dataclass(frozen=True)
class Setting:
    """One entry of the Key Schema."""
    key: str
    group: Group
    type: str = "any"            # any str int bool number list map path
    default: Any = _NO_DEFAULT
    required: bool = False
    choices: Optional[FrozenSet[Any]] = None
    aliases: Tuple[str, ...] = ()
    batch_aliases: Tuple[str, ...] = ()   # spellings accepted in a batch layer only
    sources: Tuple[Source, ...] = CAMPAIGN_SOURCES
    family: Optional[str] = None          # register / memory / cache: fault-family key
    boot: Optional[str] = None            # "firmware": only a firmware boot reads it
    path: bool = False                    # the value is a path (content enters a Record)
    build_option: Optional[str] = None    # the build.sh option a Build Setting becomes
    command_option: Optional[str] = None  # the flag that states it as a Command Option
    # The modules that act on the value (schema rule 1: a non-Neutral
    # Setting has at least one), and for a Neutral one the modules that
    # record or report it.
    consumers: Tuple[str, ...] = ()
    recorders: Tuple[str, ...] = ()
    # The probe: (view, value_a, value_b, text[, base]) - the Consumer's
    # boundary output for value_a and value_b differs, and the one for
    # value_b shows `text`; `base` holds the other Settings the probe needs
    # (a Setting that acts only with another). view is build, qemu,
    # qemu_firmware, gem5 (the launch) or gem5_run (through the controller).
    probe: Optional[Tuple[Any, ...]] = None
    # The keys a mapping-valued Setting may hold (results, cache_config).
    fields: FrozenSet[str] = frozenset()
    # The backends that act on it (None: every backend). Stated
    # for another backend, a result-changing Setting is refused and a
    # Neutral one is dropped with a warning.
    backends: Optional[FrozenSet[str]] = None
    doc: str = ""

    @property
    def has_default(self) -> bool:
        return self.default is not _NO_DEFAULT


@dataclass(frozen=True)
class Retired:
    """A key that is recognised only to say it does nothing.
    `matters(value)` is true when the value written would have
    changed something had the key worked; then the message is shown."""
    key: str
    group: Group                 # its group in the Records
    message: str
    matters: Callable[[Any], bool] = bool
    type: str = "any"


@dataclass(frozen=True)
class BoardProperty:
    """A property of a board.yaml (`section.key`), or a whole section."""
    key: str
    group: Group
    section: bool = False        # the whole section, every property in it
    read_whole: bool = False     # read by code that validates the section itself
    descriptive: bool = False    # for people; the core does not read it


@dataclass(frozen=True)
class TemplateKey:
    """A key of the template's hfim.yaml."""
    key: str
    group: Group


@dataclass(frozen=True)
class Variable:
    """An environment variable the schema names.

    kind: override (an Operator Override of `setting`), input (an Input of
    the Records on its own), machine (a Machine Binding hint: where an
    install, compiler or file is on this machine) or plumbing (process
    wiring that changes no result). A `name` ending in `*` is a pattern."""
    name: str
    group: Group
    records: bool                # an Input of the Records (ENVIRONMENT_INPUTS)
    setting: Optional[str] = None
    kind: str = "input"
    doc: str = ""


P, BO, ES, CK, IP, N = (Group.PROGRAM, Group.BUILD_OUTPUT, Group.EXECUTION_SETUP,
                        Group.CHECKPOINT, Group.INJECTION_PLAN, Group.NEUTRAL)
QEMU = frozenset({"qemu"})
GEM5 = frozenset({"gem5", "gem5-ruby"})
HARDWARE = frozenset({"hardware"})
SIMULATED_GDB = frozenset({"qemu", "hardware"})

OVP = frozenset({"ovp"})
RTL = frozenset({"rtl"})

# Backends with an instruction-count clock (the QEMU icount plugin; the
# OVP driver's instruction-count breakpoint). On the others an unstated
# injection_mode is timer, and a stated icount is refused (the
# substitution is a Derivation, not a rewrite inside the campaign).
ICOUNT_BACKENDS = frozenset({"qemu", "ovp", "rtl"})

# User annotations: a key with this prefix is no Setting, is
# kept as written and counts as Neutral. Any other unknown key is refused.
ANNOTATION_PREFIX = "x_"
BUILD = (Source.OPERATOR_OVERRIDE,) + CAMPAIGN_SOURCES

FAULT_TARGETS = frozenset({
    "register", "memory", "csr",
    # RTL only: a state element of the design (fim/core/rtl_plan.py).
    "flop",
    "cache_l1d", "cache_l1i", "cache_l2",
    "dram",
    "phys_reg", "rename_map", "rob", "lsq", "branch_pred", "cache_tag", "coherence", "tlb",
    "ecc_parity_l1d", "ecc_parity_l1i", "ecc_parity_l2",
    "cache_tag_parity",
    "ruby_mshr", "ruby_tbe", "ruby_directory", "ruby_message_buffer",
    "nvm_tags",
})

# Target names a campaign may reach for that no backend injects, with what
# the load says instead of the plain list of valid values.
REFUSED_TARGETS = {
    "ecc_parity_dram": (
        "ecc_parity_dram is not a fault target: gem5 models no DRAM check bits "
        "to flip. For DRAM errors seen through ECC, use fault: dram with "
        "dram_error_model and dram_ecc_enabled: true."),
}


# The modules that act on Settings, by short name (Setting.consumers).
_MODULES = {
    "base": "fim/campaigns/base_campaign.py",
    "register": "fim/campaigns/register_campaign.py",
    "memory": "fim/campaigns/memory_campaign.py",
    "cache": "fim/campaigns/cache_campaign.py",
    "faultlist": "fim/campaigns/faultlist_builder.py",
    "selector": "fim/campaigns/injection_point_selector.py",
    "feeder": "fim/campaigns/serial_feeder.py",
    "runner": "fim/scripts/run_campaign.py",
    "golden": "fim/scripts/run_golden.py",
    "gem5": "fim/core/gem5_simulator.py",
    "gem5_launch": "fim/core/gem5_launch.py",
    "qemu": "fim/core/qemu_controller.py",
    "qemu_launch": "fim/core/qemu_launch.py",
    "hardware": "fim/core/hardware_simulator.py",
    "hardware_view": "fim/core/hardware_view.py",
    "hardware_spec": "fim/core/hardware_spec.py",
    "lifecycle": "fim/core/lifecycle.py",
    "checkpoint_policy": "fim/core/checkpoint_policy.py",
    "manifest": "fim/core/simulator_manifest.py",
    "board": "fim/utils/board.py",
    "build": "fim/core/artifacts/adapters/sdk.py",
    "results_store": "fim/core/results_store.py",
    "writer": "fim/utils/injection_file_writer.py",
    "provenance": "fim/utils/provenance.py",
    "loader": "fim/utils/config.py",
    "fault_plan": "fim/campaigns/fault_plan.py",
    "hook_view": "fim/core/hook_view.py",
    "clock": "fim/core/clock_view.py",
    "golden_view": "fim/core/golden_view.py",
    "classifier_view": "fim/core/classifier_view.py",
    "results_view": "fim/core/results_view.py",
    "machine_binding": "fim/core/machine_binding.py",
    "campaign_view": "fim/campaigns/campaign_view.py",
    "sampling_view": "fim/campaigns/sampling_view.py",
    "board_view": "fim/utils/board_view.py",
    "ovp_view": "fim/core/ovp_view.py",
    "rtl_view": "fim/core/rtl_view.py",
}


def _s(key, group, uses="", records="", **kw) -> Setting:
    return Setting(key, group,
                   consumers=tuple(_MODULES[m] for m in uses.split()),
                   recorders=tuple(_MODULES[m] for m in records.split()), **kw)


# The cache hierarchy gem5 builds: each level's size and associativity, the
# line size, and whether there is an L2 (a board without one runs without
# one).
GEM5_CACHE_FIELDS = frozenset({"line_size", "l1i_size", "l1i_assoc", "l1d_size", "l1d_assoc",
                               "l2_enabled", "l2_size", "l2_assoc"})
# The keys of a `sampling:` block (fim/campaigns/sampling_view.py).
SAMPLING_FIELDS = frozenset({"margin", "confidence", "outcome", "min_injections",
                             "batch", "strata", "interval"})
RESULTS_FIELDS = frozenset({"save_per_injection", "save_uart_output", "save_register_dump",
                            "save_observable_state", "cleanup_injections"})


SETTINGS: Tuple[Setting, ...] = (
    # -- Program: a change rebuilds -----------------------------------------
    _s("arch", P, "build campaign_view fault_plan rtl_view", probe=("build", "riscv64", "aarch64", "aarch64")),
    # The register width GDB and the hardware session use. No
    # build takes it (build.sh compiles rv64 whatever it says), so it is
    # Execution Setup; unstated, the width comes from the ELF's arch.
    _s("xlen", ES, "hardware_view campaign_view", backends=SIMULATED_GDB),
    _s("benchmark", P, "campaign_view", type="str", required=True),
    _s("build_optflag", P, "build", sources=BUILD, build_option="--optflag",
       probe=("build", "O1", "O2", "O2"), doc="compiler optimisation level"),
    _s("build_toolchain", P, "build", sources=BUILD, build_option="--toolchain",
       probe=("build", "gcc-a", "gcc-b", "gcc-b")),
    _s("build_runtime", P, "build", sources=BUILD, build_option="--runtime",
       probe=("build", "nostdlib", "newlib", "newlib")),
    # -- Build Output: a path to a Build file --------------------------------
    _s("elf_path", BO, "golden_view campaign_view", path=True, default=None),
    _s("firmware_path", BO, "qemu_launch golden_view campaign_view", path=True, backends=QEMU),
    _s("sd_image_path", BO, "qemu_launch", path=True, boot="firmware",
       probe=("qemu_firmware", None, "sd.img", "sd.img"), backends=QEMU),
    # -- Execution Setup: a change measures the Golden again -----------------
    _s("board_spec", ES, "board_view", path=True),
    _s("cache_config", ES, "gem5_launch", fields=GEM5_CACHE_FIELDS,
       probe=("gem5", None, {"l1d_size": "64kB"}, "--l1d-size=64kB"), backends=GEM5),
    _s("cache_ecc_enabled", ES, "gem5_launch", type="bool", family="cache", backends=GEM5,
       probe=("gem5_run", None, True, "--cache-ecc")),
    _s("cache_ecc_scope", ES, "gem5_launch", family="cache", backends=GEM5),
    _s("completion_patterns", ES, "golden_view classifier_view"),
    _s("coprocess", ES, "hook_view"),
    _s("cpu_clock", ES, "gem5_launch",
       probe=("gem5", None, "600MHz", "--cpu-clock=600MHz"), backends=GEM5),
    _s("cpu_model", ES, "gem5_launch",
       probe=("gem5", "AtomicSimpleCPU", "MinorCPU", "--cpu-type=MinorCPU"), backends=GEM5),
    _s("detection_string", ES, "golden_view classifier_view", default=None),
    _s("dram_ecc_enabled", ES, "gem5_launch", type="bool", backends=GEM5,
       probe=("gem5_run", None, True, "--dram-ecc", {"dram_error_model": "single_bit"})),
    _s("dram_row_size", ES, "gem5_launch", backends=GEM5,
       probe=("gem5_run", None, 4096, "--dram-row-size=4096", {"dram_error_model": "row"})),
    _s("firmware_entry", ES, "qemu_launch", boot="firmware",
       probe=("qemu_firmware", "0x80000000", "0x80200000", "0x80200000"), backends=QEMU),
    _s("hardware", ES, "hardware_spec", backends=HARDWARE),
    _s("hooks", ES, "hook_view"),
    _s("injection_mode", ES, "clock", default="icount",
       choices=frozenset({"icount", "breakpoint", "timer", "stepi"})),
    _s("mem_backend", ES, "gem5_launch",
       probe=("gem5", "gem5_builtin", "nvmain", "--mem-backend=nvmain"), backends=GEM5),
    _s("num_cores", ES, "qemu_launch gem5_launch",
       probe=("qemu", None, 2, "-smp")),
    _s("observable_outputs", ES, "golden_view classifier_view",
       fields=frozenset({"comparison", "variables", "memory_regions"})),
    _s("probe", ES, "manifest", backends=HARDWARE),
    _s("probe_manifest", ES, "machine_binding", backends=HARDWARE),
    _s("qemu_args", ES, "qemu_launch", default=[], probe=("qemu", None, ["-d", "in_asm"], "in_asm"), backends=QEMU),
    _s("qemu_cpu", ES, "qemu_launch", probe=("qemu", None, "c906fdv", "c906fdv"), backends=QEMU),
    _s("qemu_machine", ES, "qemu_launch", probe=("qemu", None, "sifive_u", "sifive_u"), backends=QEMU),
    _s("qemu_memory", ES, "qemu_launch", probe=("qemu", None, "1G", "1G"), backends=QEMU),
    _s("qemu_path", ES, "base machine_binding", path=True, default=None, backends=QEMU),
    _s("runtime", ES, "manifest"),
    # How the benchmark talks to the world.
    _s("serial_feeder_cmd", ES, "hook_view"),
    _s("serial_pty", ES, "qemu_launch", type="bool",
       probe=("qemu", None, True, "pty"), backends=QEMU),
    # The template's hfim.yaml pins it for every campaign that does not
    # state its own.
    _s("simulator", ES, "manifest golden_view",
       sources=CAMPAIGN_SOURCES + (Source.TEMPLATE_MANIFEST,)),
    _s("simulator_backend", ES, "campaign_view",
       probe=("build", "qemu", "gem5-ruby", "gem5-se")),
    _s("simulator_manifest", ES, "machine_binding", path=True),
    _s("state_capture_function", ES, "golden_view classifier_view"),
    # Read by the gem5 launch and the energy post-processing. Execution
    # Setup, hashed by value.
    _s("gem5_binary", ES, "machine_binding",
       sources=(Source.COMMAND_OPTION,) + CAMPAIGN_SOURCES, command_option="--gem5-binary",
       probe=("gem5", "/g/a/gem5.opt", "/g/b/gem5.opt", "/g/b/gem5.opt"), backends=GEM5),
    _s("inject_config", ES, "gem5_launch",
       probe=("gem5", "/c/a/fim_inject.py", "/c/b/fim_inject.py", "/c/b/fim_inject.py"), backends=GEM5),
    _s("golden_config", ES, "gem5_launch golden", backends=GEM5,
       sources=(Source.COMMAND_OPTION,) + CAMPAIGN_SOURCES, command_option="--gem5-config"),
    # The platform the image runs on, and the arguments a campaign adds to
    # every gem5 golden and injection command (d1: the Allwinner D1
    # full-system board, its scripts golden_d1 / inject_d1).
    _s("gem5_platform", ES, "gem5_launch", backends=GEM5),
    _s("gem5_args", ES, "gem5_launch", backends=GEM5),
    _s("memory_size", ES, "gem5_launch", probe=("gem5", None, "512MB", "--mem-size=512MB"), backends=GEM5),
    _s("max_ticks", ES, "gem5_launch", backends=GEM5,
       probe=("gem5_run", None, 777, "--max-ticks=777")),
    _s("dramsim3_ini", ES, "gem5_launch", backends=GEM5),
    _s("nvmain_config", ES, "gem5_launch campaign_view", backends=GEM5),
    _s("cache_ecc_policy_l1d", ES, "gem5_launch", backends=GEM5),
    _s("cache_ecc_policy_l1i", ES, "gem5_launch", backends=GEM5),
    _s("cache_ecc_policy_l2", ES, "gem5_launch", backends=GEM5),
    _s("check_bit_fault", ES, "gem5_launch", backends=GEM5,
       probe=("gem5_run", None, True, "--check-bit-fault")),
    _s("hook_timeout", ES, "hook_view", type="int"),
    _s("mcpat", ES, "campaign_view", type="bool", backends=GEM5),
    _s("mcpat_template", ES, "campaign_view", backends=GEM5),
    _s("mcpat_binary", ES, "campaign_view", backends=GEM5),
    _s("mcpat_translator", ES, "campaign_view", backends=GEM5),
    # -- Checkpoint Setting --------------------------------------------------
    _s("checkpoint", CK, "golden_view campaign_view"),
    _s("checkpoint_locations", CK, "golden_view campaign_view", default=[]),
    # -- Injection Plan: a change reaches the Campaign Result only ----------
    _s("allow_zero_register", IP, "fault_plan", type="bool"),
    _s("auto_registers", IP, "fault_plan"),
    _s("bit_width", IP, "fault_plan", type="int", choices=frozenset({8, 16, 32, 64})),
    _s("breakpoint_kind", IP, "clock"),
    _s("cache_level_sweep", IP, "fault_plan", family="cache", backends=GEM5),
    _s("cache_set", IP, "gem5_launch fault_plan", family="cache", backends=GEM5),
    _s("cache_way", IP, "gem5_launch fault_plan", family="cache", backends=GEM5),
    _s("cache_lines", IP, "fault_plan rtl_view", family="cache", backends=GEM5 | RTL,
       choices=frozenset({"valid", "all"}),
       doc="valid (the default) picks the line among those holding data at "
           "the injection; all draws set, way and byte over the whole array"),
    _s("comparison_mode", IP, "classifier_view", choices=frozenset({"strict", "normalized"}),
       doc="strict compares the output byte for byte; normalized (the default) "
           "ignores whitespace at the start and the end of the output"),
    _s("crash_patterns", IP, "classifier_view"),
    _s("dram_error_model", IP, "gem5_launch", backends=GEM5,
       probe=("gem5_run", None, "rowhammer", "--dram-error-model=rowhammer")),
    _s("dram_multi_bit_count", IP, "gem5_launch", backends=GEM5,
       probe=("gem5_run", None, 3, "--dram-mbu-count=3", {"dram_error_model": "multi_bit"})),
    _s("fault", IP, "loader"),  # derives fault_target
    _s("fault_mask", IP, "base"),
    _s("fault_model", IP, "gem5_launch campaign_view", required=True,
       choices=frozenset({"single_bit_flip", "stuck_at_0", "stuck_at_1"}),
       probe=("gem5_run", "single_bit_flip", "stuck_at_1", "--fault-model=stuck_at_1")),
    _s("fault_persistence", IP, "gem5_launch", backends=GEM5 | OVP | RTL,
       probe=("gem5_run", "transient", "permanent", "--fault-persistence=permanent")),
    # An OVP-native permanent model, opted
    # into explicitly; HFIM's public permanent semantics stay stuck-at.
    _s("ovp_permanent_model", IP, "ovp_view", backends=OVP,
       choices=frozenset({"inverted_cell"})),
    # A generated multi-hart .stack-live
    # campaign on QEMU or OVP declares the one stack reservation its harts share.
    _s("stack_live_shared_reservation", IP, "fault_plan ovp_view", backends=QEMU | OVP),
    # Where an OVP stepi count starts, as the number of
    # steps of the reference reset before the ELF entry (0: the entry itself).
    _s("stepi_reset_steps", IP, "ovp_view", backends=OVP),
    _s("fault_target", IP, "gem5_launch campaign_view", choices=FAULT_TARGETS,
       probe=("gem5", "register", "cache_l1d", "--cpu-type=TimingSimpleCPU")),
    _s("faultlist_csv", IP, "fault_plan", path=True),
    _s("hang_icount_factor", IP, "clock"),
    _s("hardware_trigger", IP, "hardware_view", backends=HARDWARE),
    _s("include_floats", IP, "fault_plan"),
    _s("include_int", IP, "fault_plan"),
    # RTL: the pruned targets (dead by parameter, never read by the golden)
    # the seeded draw takes back.
    _s("include_pruned_targets", IP, "rtl_view", backends=RTL),
    # RTL, fault: memory: leave out the accesses the golden never reads
    # (masked by construction); off by default, so the draw is QEMU's.
    _s("prune_unread_memory", IP, "rtl_view", type="bool", backends=RTL, family="memory"),
    _s("inject_at_addr", IP, "fault_plan"),
    _s("inject_at_instruction", IP, "gem5_launch", backends=GEM5),
    _s("inject_at_offset", IP, "fault_plan"),
    _s("inject_at_symbol", IP, "fault_plan"),
    _s("injection_icounts", IP, "fault_plan"),
    _s("injection_pc_exclude", IP, "fault_plan"),
    _s("injection_timeout", IP, "loader"),  # replaces timeout
    _s("max_instructions", IP, "fault_plan", type="int", default=None),
    _s("memory_access_size", IP, "fault_plan", type="int", default=1,
       choices=frozenset({1, 2, 4, 8})),
    _s("memory_end", IP, "memory", family="memory"),
    _s("memory_per_core", IP, "fault_plan", type="bool"),
    _s("memory_random_fallback", IP, "fault_plan", type="bool"),
    _s("memory_start", IP, "memory", family="memory"),
    _s("min_instructions", IP, "fault_plan", type="int", default=0),
    _s("multi_bit_count", IP, "fault_plan", type="int"),
    _s("num_injections", IP, "campaign_view", required=True, batch_aliases=("injections",)),
    _s("ruby_target_addr", IP, "gem5_launch", backends=GEM5),
    _s("ruby_target_symbol", IP, "gem5_launch", backends=GEM5),
    _s("sampling", IP, "sampling_view", type="map", fields=SAMPLING_FIELDS),
    _s("sampling_with_replacement", IP, "fault_plan", type="bool", default=True),
    _s("section", IP, "fault_plan", family="memory"),
    _s("seed", IP, "campaign_view", required=True),
    _s("target_cluster", IP, "campaign_view"),
    _s("target_core", IP, "board_view"),
    _s("target_registers", IP, "fault_plan", family="register"),
    # RTL, fault: flop: the state elements drawn from (all, names, register
    # files, path globs).
    _s("target_elements", IP, "rtl_view", backends=RTL, family="flop"),
    _s("target_types", IP, "campaign_view", required=True, choices=FAULT_TARGETS),
    _s("target_variable", IP, "fault_plan", aliases=("target_symbol",)),
    _s("timeout", IP, "clock", required=True),
    _s("timeout_factor", IP, "clock", default=1.5),
    _s("timeout_floor", IP, "clock"),
    _s("timer_scale_factor", IP, "clock", default=0.00001),
    _s("verify_injection", IP, "fault_plan", type="bool"),
    _s("warmup_instructions", IP, "gem5_launch gem5", type="int", backends=GEM5,
       probe=("gem5_run", None, 1000, "--warmup-instr=1000")),
    # -- Neutral: no Record; Provenance lists it -----------------------------
    _s("campaign_label", N, "campaign_view"),
    _s("campaign_name", N, "campaign_view", default=None),
    _s("checkpoint_dir", N, "campaign_view"),
    _s("continue_on_error", N, "results_view", type="bool", default=True),
    _s("description", N, records="provenance"),
    _s("gdb_path", N, "machine_binding", default=None),
    _s("gdb_port", N, "campaign_view", type="int", default=1234, backends=QEMU),
    _s("golden_dir", N, "results_view"),
    # The path is neutral; stated or not enters the Golden
    # (staleness.PRESENCE_SETTINGS), because it decides which console the
    # Golden records.
    _s("guest_uart_serial", N, "qemu_launch", boot="firmware",
       probe=("qemu_firmware", None, "guest-uart.txt", "chardev:fim_guest_uart"), backends=QEMU),
    _s("log_level", N, "campaign_view", default="INFO",
       choices=frozenset({"DEBUG", "INFO", "WARNING", "ERROR"})),
    # `workers` is the batch vocabulary of the server's dispatcher.
    _s("num_workers", N, "campaign_view", type="int", batch_aliases=("workers",),
       sources=(Source.COMMAND_OPTION,) + CAMPAIGN_SOURCES, command_option="--workers"),
    _s("output_dir", N, "results_view", default="results"),
    # RTL: start each fault from the golden's checkpoints and stop a bit flip
    # whose state is the golden's again. It changes no record, only the time.
    # No default: absent is on (rtl_view), and other backends never see it.
    _s("rtl_checkpoints", N, "rtl_view", type="bool", backends=RTL),
    _s("precise_stop_margin", N, "clock"),
    # The escape hatch that lets precise_stop_margin act (base_campaign).
    _s("precise_stop_margin_i_know_it_is_broken", ES, "clock"),
    _s("qmp_port", N, "campaign_view", type="int", default=4444, backends=QEMU),
    _s("results", N, "golden_view classifier_view results_view", fields=RESULTS_FIELDS, default={
        "save_per_injection": True,
        "save_uart_output": True,
        "save_register_dump": False,
        "save_observable_state": True,
        "cleanup_injections": False,
    }),
    _s("results_store", N, "results_view", sources=CAMPAIGN_SOURCES + (Source.TEMPLATE_MANIFEST,)),
)

# Values hfim writes for itself while a campaign runs (Run Facts). They
# are not Settings: no Source may state them. A key that starts with `_`
# is a Run Fact by convention; these do not follow it.
RUN_FACTS: Mapping[str, str] = {
    "benchmark_elf": "the ELF a gem5 or hardware run loads, set from elf_path",
}


# Keys a campaign may still state that no longer do anything: each one is
# dropped with its message. None today; a key that stops working is added
# here so the files that state it keep loading for a release.
RETIRED: Tuple[Retired, ...] = ()

BOARD: Tuple[BoardProperty, ...] = (
    BoardProperty("cpu.clusters", ES),
    BoardProperty("cpu.harts", ES),
    BoardProperty("cpu.clock_hz", ES),
    BoardProperty("emulation.exit_device", ES),
    BoardProperty("emulation.timing", ES),
    BoardProperty("emulation.icount_shift", ES),
    BoardProperty("emulation.requires_qemu_patches", ES),
    # The QEMU machine the board is: the board owns it, a
    # campaign may state its own, the package's default comes last.
    BoardProperty("emulation.qemu_machine", ES),
    BoardProperty("emulation.qemu_cpu", ES),
    BoardProperty("emulation.qemu_memory", ES),
    BoardProperty("emulation.boot_seconds", N),
    # The machine gem5 builds: the board owns its CPU model,
    # clock and memory size as it owns its QEMU machine, under the same
    # order (campaign, board, package default). The cache section is read
    # whole, below.
    BoardProperty("cpu.model", ES),
    BoardProperty("cpu.clock", ES),
    BoardProperty("memory.size", ES),
    # cpu.cores is read only for the Concurrency Cap: it decides
    # how many injections run at once, never what one injection computes.
    BoardProperty("cpu.cores", N),
    # Sections that are Neutral as a whole.
    *(BoardProperty(s, N, section=True)
      for s in ("memory_map", "caches", "notes", "description", "board", "injection_targets")),
    # Sections read as a whole by code that validates them itself: the gem5
    # cache hierarchy (fim.utils.board.gem5_shape, the gem5 launch and the
    # cache_set / cache_way checks) and the hardware section (hardware_spec).
    BoardProperty("cache", ES, section=True, read_whole=True),
    BoardProperty("hardware", ES, section=True, read_whole=True),
    # What the machine the board is plugged into needs: checked by hfim
    # doctor, not part of how a run reaches the board, so a package added
    # to the list leaves every Build and Golden unchanged.
    BoardProperty("hardware.host", N),
    # The hardware description a person reads; the core does not read it.
    # Execution Setup in the Records.
    *(BoardProperty(s, ES, section=True, descriptive=True)
      for s in ("tlb", "interrupt_controller", "peripherals",
                # Protocol, ruby_binary, controllers of the Ruby board. The
                # Ruby binary comes from the Simulator Install, so this stays
                # a description.
                "coherence")),
    *(BoardProperty(p, ES, descriptive=True)
      for p in ("cpu.pipeline", "cpu.voltage",
                # The memory section is read for its size alone.
                "memory.type", "memory.channels", "memory.ranks_per_channel",
                "memory.address_range", "memory.nvmain_config")),
)

TEMPLATE: Tuple[TemplateKey, ...] = (
    *(TemplateKey(k, P) for k in ("toolchain", "build", "build_inputs", "startup")),
    *(TemplateKey(k, N) for k in ("template", "version", "description", "core",
                                  "simulator", "board", "results_store", "sdk",
                                  # The GDB server in front of a physical board.
                                  "probe")),
)

VARIABLES: Tuple[Variable, ...] = (
    Variable("OPTFLAG", P, records=True, setting="build_optflag", kind="override"),
    Variable("HFIM_NO_ONE_INSN_PER_TB", ES, records=True,
             doc="QEMU without one-insn-per-tb (imprecise stops)"),
    Variable("HFIM_RUNTIME", ES, records=False, setting="runtime", kind="override",
             doc="the Simulator Form; enters the Records through the Simulator Install"),
    Variable("HFIM_RESULTS_STORE", N, records=False, setting="results_store", kind="override"),
    # Machine Binding hints. What they point at enters the Records through
    # the ports (Simulator Install, Toolchain), not their value.
    Variable("HFIM_HOME", N, records=False, kind="machine"),
    Variable("HFIM_SIM_*", ES, records=False, kind="machine",
             doc="a simulator package's native install root"),
    Variable("HFIM_PROBE_*", ES, records=False, kind="machine"),
    Variable("HFIM_SDK", P, records=False, kind="machine"),
    # Where installs go and come from. The install prefix enters no Record;
    # what is installed does, through the ports.
    Variable("HFIM_NATIVE_ROOT", N, records=False, kind="machine",
             doc="where native simulator installs go; default $HFIM_HOME/sim"),
    Variable("HFIM_PACKAGE_ORG", N, records=False, kind="machine",
             doc="the git organisation hfim, hfim-sdk and simulators install from"),
    Variable("HFIM_SERVER_PLAN", N, records=False, kind="machine",
             doc="where this host's Server Plan is; default /etc/hfim/server.yaml"),
    Variable("HFIM_TOOLCHAINS", ES, records=False, kind="machine",
             doc="the machine's ELF toolchain profile; the resolved binaries identify the simulator"),
    Variable("RISCV_CC", P, records=False, kind="machine"),
    Variable("AARCH64_CC", P, records=False, kind="machine"),
    Variable("FIM_GEM5_BINARY", ES, records=False, kind="machine"),
    Variable("FIM_GEM5_IMAGE", ES, records=False, kind="machine"),
    Variable("FIM_GEM5_LD_PATH", ES, records=False, kind="machine"),
    Variable("FIM_GEM5_CONFIGS", ES, records=False, kind="machine"),
    Variable("FIM_USER_VENV", ES, records=False, kind="machine",
             doc="the interpreter a serial feeder runs with"),
    Variable("FIM_ROOT", N, records=False, kind="machine"),
    Variable("HFIM_RTL_MAX_TESTBENCHES", N, records=False, kind="machine",
             doc="the most RTL testbenches one process runs at a time (1 in a Server Job)"),
    # Process wiring.
    Variable("FIM_WORKER_INDEX", N, records=False, kind="plumbing"),
    Variable("HFIM_JOB_ID", N, records=False, kind="plumbing"),
    Variable("HFIM_QMP_RETRIES", N, records=False, kind="plumbing"),
    Variable("FIM_LOG_DIR", N, records=False, kind="plumbing"),
    Variable("FIM_GEM5_STDERR_SPILL", N, records=False, kind="plumbing",
             doc="enable bounded native full-system gem5 stderr capture on this worker"),
    Variable("FIM_GEM5_STDERR_MAX_BYTES", N, records=False, kind="plumbing",
             doc="allocated bytes allowed for one bounded stderr capture, default 64 MiB"),
    Variable("FIM_GEM5_STDERR_MIN_FREE_BYTES", N, records=False, kind="plumbing",
             doc="free-byte floor for the worker's capture filesystem, default zero"),
    Variable("HFIM_RESULTS_DIR", N, records=False, kind="plumbing"),
    Variable("HFIM_TEMPLATE_ORG", N, records=False, kind="plumbing"),
    Variable("HFIM_INDEX_URL", N, records=False, kind="plumbing",
             doc="the package index hfim init and the install listings read; off uses the built-in copy"),
    Variable("HFIM_CAMPAIGN_MACHINE", N, records=False, kind="plumbing"),
    Variable("HFIM_WORKSPACE", N, records=False, kind="plumbing"),
)


def variable(name: str) -> Optional[Variable]:
    """The declared Variable of an environment variable name, or None."""
    for v in VARIABLES:
        if v.name == name or (v.name.endswith("*") and name.startswith(v.name[:-1])):
            return v
    return None


# ---------------------------------------------------------------------------
# The table is checked when this module is imported: a key declared twice,
# or an alias that is also a key, refuses to load (as classification._table
# refused a key classified twice).
# ---------------------------------------------------------------------------

def _check_table() -> None:
    seen: Dict[str, str] = {}

    def claim(key: str, what: str) -> None:
        if key in seen:
            raise ValueError(f"Key Schema: {key!r} declared as {seen[key]} and as {what}")
        seen[key] = what

    for s in SETTINGS:
        claim(s.key, "a Setting")
        for a in s.aliases + s.batch_aliases:
            claim(a, f"an alias of {s.key}")
        if (Source.COMMAND_OPTION in s.sources) != bool(s.command_option):
            raise ValueError(f"Key Schema: {s.key} names a command option and no flag, or the reverse")
        if s.default is not _NO_DEFAULT and s.required:
            raise ValueError(f"Key Schema: {s.key} is required and has a default")
        # Schema rule 1: a Setting with no Consumer cannot be declared. A
        # Neutral one may name only a Recorder.
        if not s.consumers and not (s.group is Group.NEUTRAL and s.recorders):
            raise ValueError(f"Key Schema: {s.key} names no Consumer"
                             + ("" if s.group is not Group.NEUTRAL else " and no Recorder"))
    for r in RETIRED:
        claim(r.key, "a Retired Key")
    for f in RUN_FACTS:
        claim(f, "a Run Fact")
    boards = [b.key for b in BOARD]
    if len(boards) != len(set(boards)):
        raise ValueError("Key Schema: a board property declared twice")
    templates = [t.key for t in TEMPLATE]
    if len(templates) != len(set(templates)):
        raise ValueError("Key Schema: a template key declared twice")


_check_table()

BY_KEY: Mapping[str, Setting] = {s.key: s for s in SETTINGS}
RETIRED_BY_KEY: Mapping[str, Retired] = {r.key: r for r in RETIRED}


# ---------------------------------------------------------------------------
# Reads that stay outside the Resolver and its Views.
#
# The reader guard (tests/configuration/test_reader_guard.py) finds every
# configuration read, file read and environment read in fim/ outside the
# configuration package and the View modules. Each one left is declared
# here with the reason it is not configuration, or cannot wait for a
# resolution; the guard fails on any read not declared and on any
# declaration no read matches. Counts are exact, so a second reader of the
# same thing in the same module is a new read.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReadException:
    path: str          # the module, repository-relative
    kind: str          # env | yaml (the guard's kinds)
    key: str           # the variable, or the expression naming it; "" for yaml
    count: int
    reason: str


READ_EXCEPTIONS: Tuple[ReadException, ...] = (
    ReadException("fim/install/self_install.py", "env", "PATH", 1,
                  "whether the folder pip put the hfim command in is on the shell's "
                  "PATH, for hfim doctor's hint. Describes the shell, changes no result."),
    ReadException("fim/install/self_install.py", "env", "SHELL", 1,
                  "which startup file (~/.zshrc or ~/.bashrc) hfim doctor's PATH hint "
                  "names. Describes the shell, changes no result."),
    ReadException("fim/utils/logger.py", "env", "FIM_LOG_DIR", 1,
                  "where the log goes (default_log_dir); logging starts before any "
                  "configuration is resolved. Process wiring, changes no result."),
    ReadException("fim/cli.py", "env", "FIM_LOG_DIR", 1,
                  "the log directory a reporting or installing command names for itself, "
                  "set before anything under fim/ is imported, so it leaves no ./logs "
                  "behind. Process wiring, changes no result."),
    ReadException("fim/core/gem5_controller.py", "env", "FIM_GEM5_STDERR_SPILL", 1,
                  "the native full-system gem5 worker's opt-in to bounded stderr capture, "
                  "an operational evidence policy read when launching the simulator."),
    ReadException("fim/core/stderr_spill.py", "env", "name", 1,
                  "the capture worker's declared FIM_GEM5_STDERR_MAX_BYTES and "
                  "FIM_GEM5_STDERR_MIN_FREE_BYTES, validated by the same byte-count reader."),
    ReadException("fim/core/artifacts/inputs.py", "env", "name", 1,
                  "the Records' Environment port: it reads the declared Inputs "
                  "(ENVIRONMENT_INPUTS) by name, so each enters its Record."),
    ReadException("fim/core/artifacts/staleness.py", "env", "CAMPAIGN_MACHINE_ENV", 1,
                  "HFIM_CAMPAIGN_MACHINE: which machine a Record was made on, stamped "
                  "into created_by. Provenance, changes no result."),
    ReadException("fim/core/artifacts/workspace.py", "env", "WORKSPACE_ENV", 1,
                  "HFIM_WORKSPACE: the Server's shared Workspace for Builds and Goldens. "
                  "Where Artifacts are stored, not what they are."),
    ReadException("fim/provision/plan.py", "env", "PLAN_PATH_ENV", 1,
                  "HFIM_SERVER_PLAN: where this host's Server Plan is, which says "
                  "whether the host is a Server. Machine wiring, changes no result."),
    ReadException("fim/remote/access/credentials/token.py", "env", "str(s['env'])", 1,
                  "the variable a Server Entry names for its access token. A "
                  "credential of the Member, not configuration."),
    ReadException("fim/core/rtl_protocol.py", "env", "JOB_ENV", 1,
                  "HFIM_JOB_ID: the Server Job this process runs, in the names of the RTL "
                  "testbench containers it starts. Process wiring, changes no result."),
    ReadException("fim/core/rtl_simulator.py", "env", "MAX_TESTBENCHES_ENV", 1,
                  "HFIM_RTL_MAX_TESTBENCHES: how many RTL testbenches this machine lets one "
                  "process run at a time. Machine wiring; the rows are the same for any "
                  "number."),
    ReadException("fim/scripts/run_campaign.py", "env", "HFIM_JOB_ID", 2,
                  "whether a Server Job id is already set, and setting it from "
                  "--campaign-id/--inject-index for the RTL container names. Process "
                  "wiring, changes no result."),
    ReadException("fim/cli.py", "env", "HFIM_TEMPLATE_ORG", 1,
                  "the git organisation `hfim init` clones templates from (a mirror). "
                  "Read before any repository exists."),
    ReadException("fim/install/home.py", "yaml", "", 1,
                  "read_state: hfim's own small state files, such as a repository's "
                  ".hfim/template.yaml (what `hfim init` copied). Local state, not "
                  "configuration."),
    ReadException("fim/core/simulator_manifest.py", "yaml", "", 1,
                  "read_package_file: the manifest.yaml of an installed package (simulator, "
                  "probe, SDK). The Machine Binding's input, not configuration."),
    ReadException("fim/install/index.py", "env", "HFIM_INDEX_URL", 1,
                  "where the package index is, for the template and package listings. "
                  "Names and descriptions, changes no result."),
    ReadException("fim/install/index.py", "yaml", "", 1,
                  "the package index (index.yaml): the names and descriptions of the "
                  "known templates and packages. Not configuration."),
    ReadException("fim/cli.py", "yaml", "", 1,
                  "_first_campaign: only the include: lines of a new repository's campaign "
                  "files, so `hfim init` names a runnable one in its next step. Runs "
                  "nothing, changes no result."),
    ReadException("fim/provision/package.py", "yaml", "", 1,
                  "an hfim-server checkout's manifest.yaml (Server provisioning)."),
    ReadException("fim/provision/plan.py", "yaml", "", 1,
                  "the Server's provisioning plan (Server provisioning)."),
    ReadException("fim/remote/commands.py", "yaml", "", 1,
                  "a value typed on the command line of `hfim remote`, parsed as YAML."),
    ReadException("fim/remote/servers.py", "yaml", "", 1,
                  "read_servers_file: the Member's Server Entries (servers.yaml), how to "
                  "reach a Server. Access, not configuration."),
)


# ---------------------------------------------------------------------------
# Projections: the key lists derived from the table above.
# ---------------------------------------------------------------------------

def setting(key: str) -> Setting:
    return BY_KEY[key]


KEY_ALIASES: Dict[str, str] = {a: s.key for s in SETTINGS for a in s.aliases}
BATCH_ALIASES: Dict[str, str] = {a: s.key for s in SETTINGS for a in s.batch_aliases}

# Every key the loader accepts from a campaign: the Settings, their aliases
# and the Retired Keys.
ACCEPTED_KEYS: FrozenSet[str] = frozenset(
    {s.key for s in SETTINGS} | set(KEY_ALIASES) | {r.key for r in RETIRED})

REQUIRED_KEYS: FrozenSet[str] = frozenset(s.key for s in SETTINGS if s.required)


def defaults() -> Dict[str, Any]:
    """The Built-in Defaults, a fresh copy each call."""
    return {s.key: copy.deepcopy(s.default) for s in SETTINGS if s.has_default}


def choices(key: str) -> FrozenSet[Any]:
    return BY_KEY[key].choices


def _typed(kind: str):
    keys = [s.key for s in SETTINGS if s.type == kind]
    keys += [a for s in SETTINGS if s.type == kind for a in s.aliases]
    keys += [r.key for r in RETIRED if r.type == kind]
    return tuple(sorted(keys))


BOOL_KEYS: Tuple[str, ...] = _typed("bool")
INT_KEYS: Tuple[str, ...] = _typed("int")

BUILD_SETTINGS: Dict[str, str] = {s.key: s.build_option for s in SETTINGS if s.build_option}
BUILD_SETTING_KEYS: Tuple[str, ...] = tuple(BUILD_SETTINGS)

FIRMWARE_BOOT_KEYS: Tuple[str, ...] = tuple(sorted(s.key for s in SETTINGS if s.boot == "firmware"))


def family_keys(family: str) -> FrozenSet[str]:
    return frozenset(s.key for s in SETTINGS if s.family == family)


# The Key Classification of campaign keys: every Setting, alias and Retired
# Key with its group (an alias has its Setting's group).
CONFIG_CLASSIFICATION: Dict[str, Group] = {
    **{s.key: s.group for s in SETTINGS},
    **{a: s.group for s in SETTINGS for a in s.aliases},
    **{r.key: r.group for r in RETIRED},
}
PATH_SETTINGS: FrozenSet[str] = frozenset(s.key for s in SETTINGS if s.path)

# Every path-valued Setting the Resolver makes absolute against the
# repository root: the content-fingerprinted ones above and
# the directories and files whose path, not content, is the value.
ROOTED_SETTINGS: FrozenSet[str] = PATH_SETTINGS | frozenset({
    "output_dir", "golden_dir", "checkpoint_dir", "dramsim3_ini", "nvmain_config",
    "gem5_binary", "inject_config", "golden_config", "gdb_path",
    "mcpat_template", "mcpat_binary", "mcpat_translator"})
# Of those, the ones that name a program: a bare name is looked up on PATH.
EXECUTABLE_SETTINGS: FrozenSet[str] = frozenset({"qemu_path", "gdb_path", "gem5_binary",
                                                "mcpat_binary"})

BOARD_CLASSIFICATION: Dict[str, Group] = {
    b.key: b.group for b in BOARD if not b.section and not b.descriptive}
BOARD_NEUTRAL_SECTIONS: FrozenSet[str] = frozenset(
    b.key for b in BOARD if b.section and b.group is Group.NEUTRAL)
BOARD_READ_SECTIONS: FrozenSet[str] = frozenset(b.key for b in BOARD if b.read_whole)
BOARD_DESCRIPTIVE_SECTIONS: FrozenSet[str] = frozenset(
    b.key for b in BOARD if b.section and b.descriptive)
BOARD_DESCRIPTIVE: FrozenSet[str] = frozenset(
    b.key for b in BOARD if not b.section and b.descriptive)

TEMPLATE_CLASSIFICATION: Dict[str, Group] = {t.key: t.group for t in TEMPLATE}

ENVIRONMENT_INPUTS: Dict[str, Group] = {v.name: v.group for v in VARIABLES if v.records}

# The value domain of observable_outputs.comparison (a key inside a Setting).
OBSERVABLE_COMPARISONS: FrozenSet[str] = frozenset({"exact", "tolerance"})
