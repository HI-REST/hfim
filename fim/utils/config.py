# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Campaign configuration validation and loading utilities.

This module provides utilities for loading and validating YAML campaign
configurations. It ensures all required fields are present and validates
field values against constraints.
"""

import json
import os
import warnings
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
import yaml

from fim.core.configuration import schema as _schema


class ConfigError(Exception):
    """Base exception for configuration errors."""
    pass


class ConfigValidationError(ConfigError):
    """Raised when configuration validation fails."""
    pass


class ConfigFileNotFoundError(ConfigError):
    """Raised when configuration file doesn't exist."""
    pass


# Required fields for all campaigns
REQUIRED_FIELDS: Set[str] = set(_schema.REQUIRED_KEYS)

# Valid values for enumerated fields
#
# Schema: two keys name the fault target.
#   - target_types: List[str] - the list form; only "register"/"memory"
#   - fault_target: str       - the canonical key, read by _run_gem5_campaign
#                               with values like "cache_l1d", "memory", "dram"
# `fault_target` is the ONE canonical key, accepted by the validator with the
# full target taxonomy. `target_types` stays as a compatibility alias - if
# only it is present we derive `fault_target = target_types[0]` at load time.
#
# Keep this set aligned with FIMController's C++ validTypes set in
# hfim-sim-gem5/integration/simobjects-fim/fim/fim_controller.cc (the C++ uses
# the un-suffixed "cache" because cache level is implicit via the wired
# target_cache SimObject; the campaign layer uses level-suffixed forms
# because that's how _run_gem5_campaign dispatches via prefix match).
VALID_FAULT_TARGETS: Set[str] = set(_schema.FAULT_TARGETS)

# Backward-compat: target_types list accepts the same taxonomy.
VALID_TARGET_TYPES: Set[str] = VALID_FAULT_TARGETS

VALID_FAULT_MODELS: Set[str] = set(_schema.choices("fault_model"))
VALID_LOG_LEVELS: Set[str] = set(_schema.choices("log_level"))
VALID_BIT_WIDTHS: Set[int] = set(_schema.choices("bit_width"))
VALID_MEMORY_SIZES: Set[int] = set(_schema.choices("memory_access_size"))

# A memory injection on the simulator backends (QEMU, gem5) is a one-byte
# read-modify-write, and faultlist replay rejects any bit outside [0,7] for
# memory targets. Defaulting wider promised a bit width those injectors cannot
# deliver: the mask ANDed to zero and the fault silently flipped nothing. The
# hardware backend reads and writes the whole memory_access_size word.
DEFAULT_MEMORY_ACCESS_SIZE: int = _schema.setting("memory_access_size").default


def memory_word_bytes(config: Dict[str, Any]) -> int:
    """The memory word a campaign draws faults in: the drawn address is
    aligned to it, the faultlist draws bits below its width, and a backend
    that writes whole words (hardware) reads and writes exactly it."""
    return int(config.get("memory_access_size", DEFAULT_MEMORY_ACCESS_SIZE))


def derived_bit_width(config: Dict[str, Any]) -> int:
    """The bit width a campaign can actually
    flip. Explicit bit_width wins (validate_config refuses one wider than a
    memory-only campaign's access); otherwise it is derived from the target
    (memory -> access size in bits, registers -> 64)."""
    explicit = config.get("bit_width")
    if explicit is not None:
        return int(explicit)
    targets = config.get("target_types") or []
    if "memory" in targets or config.get("fault") == "memory":
        return memory_word_bytes(config) * 8
    return 64


VALID_COMPARISON_MODES: Set[str] = set(_schema.OBSERVABLE_COMPARISONS)
VALID_INJECTION_MODES: Set[str] = set(_schema.choices("injection_mode"))

# One definition, so a config that omits the key cannot mean one thing to
# the golden run and another to the campaign. They disagreed: the golden
# defaulted to icount and every campaign path to timer, so the plugin was
# loaded for the reference run and not for the injected ones.
#
# The value is timer even though icount is the clock a reproducible
# campaign wants. icount needs the instruction counts the golden run
# writes to trace.json, and raises rather than quietly changing clock
# when they are absent. That is right for a config that ASKED for icount
# and wrong as the answer for one that said nothing, so as a default it
# turns every campaign with a countless golden into a hard failure.
# Documentation steers a reproducible campaign to set icount explicitly.
INJECTION_MODE_DEFAULT: str = _schema.setting("injection_mode").default
# target_core: arriving: the fault goes into the registers of the hart
# whose arrival at the breakpoint is the stop (QEMU, RTL).
ARRIVING = "arriving"
ARRIVING_BACKENDS = ("qemu", "rtl")


def _check_arriving(config: Dict[str, Any], num_cores: Any) -> None:
    """target_core: arriving names the hart that stops at a breakpoint, so
    it needs a breakpoint, several harts, a register fault and a backend
    that knows which hart stopped (QEMU, RTL)."""
    backend = str(config.get("simulator_backend") or "qemu")
    problems = []
    if backend not in ARRIVING_BACKENDS:
        problems.append(f"the {backend} backend does not say which hart arrived at the point "
                        f"(QEMU and RTL do)")
    if config.get("injection_mode", INJECTION_MODE_DEFAULT) != "breakpoint":
        problems.append("it names the hart that arrives at a breakpoint: state injection_mode: "
                        "breakpoint")
    if not isinstance(num_cores, int) or num_cores <= 1:
        problems.append("a single core has no other hart: it needs num_cores above 1")
    types = config.get("target_types") or [config.get("fault") or "register"]
    types = [types] if isinstance(types, str) else list(types)
    if any(t != "register" for t in types) or config.get("memory_per_core"):
        problems.append("it chooses whose registers take the fault: a register campaign only "
                        "(memory is shared by every hart)")
    if problems:
        raise ConfigValidationError("target_core: arriving: " + "; ".join(problems) + ".")


def _check_shared_stack(config: Dict[str, Any], num_cores: Any) -> None:
    """.stack-live on QEMU with several harts, by the rule of the OVP backend
    (ovp_plan.check_config): the window [sp, top) of one hart is that hart's
    own stack only when every hart shares one reservation. With private stacks
    carved inside one region it runs over the stacks of the other harts, and
    neither the symbols nor sp tell the two apart, so the campaign says it."""
    if (str(config.get("simulator_backend") or "qemu") != "qemu"
            or not isinstance(num_cores, int) or num_cores <= 1
            or ".stack-live" not in (config.get("section"), config.get("memory_start"))
            or "memory" not in (config.get("target_types") or [])):
        return
    decl = config.get("stack_live_shared_reservation")
    if not config.get("faultlist_csv"):         # a row of a list names its address
        mode = config.get("injection_mode", INJECTION_MODE_DEFAULT)
        if mode != "breakpoint":
            raise ConfigValidationError(
                f".stack-live with num_cores {num_cores} on QEMU needs injection_mode: "
                f"breakpoint (the live sp of the target hart); {mode} would need each hart's "
                f"own SP envelope.")
        if not decl:
            raise ConfigValidationError(
                f".stack-live with num_cores {num_cores} on QEMU: declare "
                f"stack_live_shared_reservation (bottom, top, harts): one bottom/top pair and "
                f"an sp inside it do not tell a shared reservation from private stacks the "
                f"startup carves inside it. With private stacks, give the range of one hart's "
                f"stack with memory_start and memory_end.")
    harts = list(range(num_cores))
    if decl and not (isinstance(decl, dict) and set(decl) == {"bottom", "top", "harts"}
                     and all(isinstance(decl[k], str) and decl[k] for k in ("bottom", "top"))
                     and isinstance(decl["harts"], list)
                     and all(type(h) is int for h in decl["harts"])
                     and decl["harts"] == harts):
        raise ConfigValidationError(
            f"stack_live_shared_reservation: {decl!r} must be {{bottom: <symbol>, top: "
            f"<symbol>, harts: {harts}}} (every hart of the campaign).")


# Default values for optional fields
# The Built-in Defaults, projected from the Key Schema.
DEFAULTS: Dict[str, Any] = _schema.defaults()



# A key may be renamed for clarity without breaking the campaigns already
# written against the old name: both are accepted, the canonical one wins
# if a config somehow carries both, and everything downstream reads one
# name only.
KEY_ALIASES: Dict[str, str] = dict(_schema.KEY_ALIASES)


# Keys that are still accepted but have never done anything. A config that
# sets one to something other than the value that changes nothing gets a
# warning saying so (and what to use), and the key is dropped.
# The Retired Keys: key -> (matters, message).
INERT_KEYS = {r.key: (r.matters, r.message) for r in _schema.RETIRED}


def _apply_key_aliases(config: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve accepted spellings to the canonical key, and drop inert ones."""
    out = dict(config)
    for key, (matters, message) in INERT_KEYS.items():
        if key in out:
            if matters(out.pop(key)):
                warnings.warn(message, stacklevel=3)
    # injection_timeout is the exact per-injection cap: it replaces timeout
    # (which may be "auto", derived from the golden) rather than defaulting it.
    if "injection_timeout" in out:
        out["timeout"] = out.pop("injection_timeout")
    for alias, canonical in KEY_ALIASES.items():
        if alias in out:
            value = out.pop(alias)
            out.setdefault(canonical, value)
    return out


# The Build Settings. A campaign may set them (or a file it includes); the
# Build Invocation (fim.core.artifacts.adapters.sdk) hands them to the SDK's
# build.sh.
BUILD_SETTING_KEYS = _schema.BUILD_SETTING_KEYS

def check_template_data(data: Dict[str, Any], manifest: str) -> None:
    """Refuse every key of the template's hfim.yaml that no schema entry
    declares; `x_` keys are notes."""
    from fim.core.artifacts.classification import TEMPLATE_CLASSIFICATION
    if isinstance(data, dict):
        for key in data:
            if (key not in TEMPLATE_CLASSIFICATION
                    and not str(key).startswith(_schema.ANNOTATION_PREFIX)):
                raise _unknown_key_error(str(key), f" in {manifest}",
                                         TEMPLATE_CLASSIFICATION)


def check_template_manifest(config_path: str) -> None:
    """check_template_data on the hfim.yaml of the campaign's repository."""
    from fim.core.configuration.sources import read_template
    template = read_template(config_path)
    if template is not None:
        check_template_data(template.data, template.path)


# A batch file describes several campaigns that share a configuration, as
# `defaults` plus one entry per campaign. A Server runs these through its
# own dispatcher; these two functions let hfim read the same file here, so
# a sweep written once runs in either place.
BATCH_KEYS = ("defaults", "campaigns")

# The batch vocabulary is the one the Server's dispatcher uses, which is
# not quite the campaign one. `fault:` and `section:` already normalise in
# apply_defaults; this is the rest.
_BATCH_ALIASES = dict(_schema.BATCH_ALIASES)


def pick_benchmark_elf(benchmark: str, candidates: List[str],
                       arch: Optional[str] = None,
                       backend: Optional[str] = None) -> Optional[str]:
    """Choose among hfim-sdk's benchmarks/<b>/build/<b>_<arch>[_gem5].elf.

    sorted(...)[0] ignored both the arch and the backend: with an aarch64
    and a riscv64 build side by side a riscv64 campaign got the aarch64 ELF,
    and a QEMU campaign could get the gem5-SE build. Prefer the exact name
    for this arch/backend; fall back to the first-in-order pick only when
    nothing matches.

    A gem5 backend runs the gem5-se build target, which hfim-sdk writes as
    <b>_<arch>_gem5.elf: that name, or another gem5-se build, never the
    first in order (a stray <b>_riscv64.elf sorts first and is a
    bare-metal program gem5's SE mode cannot run). None when there is
    no gem5-se build."""
    if not candidates:
        return None
    if str(backend or "qemu").startswith("gem5"):
        exact = f"{benchmark}_{arch or 'riscv64'}_gem5.elf"
        se_builds = [c for c in sorted(candidates) if c.endswith("_gem5.elf")]
        return next((c for c in se_builds if os.path.basename(c) == exact),
                    se_builds[0] if se_builds else None)
    exact = f"{benchmark}_{arch or 'riscv64'}.elf"
    for c in sorted(candidates):
        if os.path.basename(c) == exact:
            return c
    not_gem5 = [c for c in sorted(candidates) if not c.endswith("_gem5.elf")]
    return (not_gem5 or sorted(candidates))[0]


def make_campaign_id(benchmark: str, label: Optional[str] = None, now=None) -> str:
    """The name of a campaign's result directory: `<benchmark>_<timestamp>`,
    or `<benchmark>_<label>_<timestamp>` when campaign_label is set, with a
    timestamp to the microsecond (`%Y%m%d_%H%M%S_%f`).

    One rule for every Campaign Machine: a local campaign names itself with
    it, and `hfim run --on` names each Server Campaign with it before the
    Submission leaves the Local Machine.
    """
    from datetime import datetime
    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S_%f")
    if label:
        return f"{benchmark}_{label}_{timestamp}"
    return f"{benchmark}_{timestamp}"


def is_batch_config(config: Dict[str, Any]) -> bool:
    """True when this file describes several campaigns rather than one."""
    return isinstance(config, dict) and "campaigns" in config


def name_batch_entries(entries: List[Dict[str, Any]], stem: str) -> None:
    """Give each batch entry a campaign_name of its own, `<name>-<i>`
    (the entry's own name, else the batch file's stem): the local batch and
    the Submission name entries the same way."""
    for i, entry in enumerate(entries, 1):
        name = entry.get("campaign_name") or stem
        entry.setdefault("campaign_name", f"{name}-{i}")


def batch_entry_label(entry: Mapping[str, Any]) -> Tuple[str, str]:
    """(benchmark, target) of a batch entry as written, for a progress line."""
    return (str(entry.get("benchmark", "?")),
            str(entry.get("fault") or entry.get("section") or ""))


def stated_output_dir(raw: Mapping[str, Any]) -> Any:
    """The output_dir a campaign or batch file states, before resolution
    (a batch states it under defaults:)."""
    return raw.get("output_dir") or (raw.get("defaults") or {}).get("output_dir")


def stated_benchmark(raw: Mapping[str, Any]) -> Any:
    """The benchmark a campaign file states, before resolution."""
    return raw.get("benchmark") if isinstance(raw, Mapping) else None


def expand_batch(config: Dict[str, Any], base: Optional[str] = None) -> List[Dict[str, Any]]:
    """One campaign config per entry, defaults merged in.

    Keys outside `defaults` and `campaigns` (campaign_name, simulator, and
    anything else stated once for the whole file) apply to every entry, so
    a batch does not have to repeat them inside defaults. An entry's own
    keys win over both.

    `include:` may appear in each of the three layers; an entry
    includes its own files first, then those of `defaults:`, then those at
    the top, so the closer layer wins here too. With `base`, the batch
    file's directory, every include path is made absolute against it, so
    the entry's campaign file resolves wherever it is written.

    Raises ConfigValidationError when the file is not a usable batch, since
    the alternative is validating it as a single campaign and reporting a
    pile of missing fields that are in fact present, one level down.
    """
    campaigns = config.get("campaigns")
    if not isinstance(campaigns, list) or not campaigns:
        raise ConfigValidationError(
            "a batch file needs a non-empty `campaigns:` list, one entry per "
            "campaign")

    defaults = config.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigValidationError("`defaults:` must be a mapping")

    shared = {k: v for k, v in config.items() if k not in BATCH_KEYS}

    out: List[Dict[str, Any]] = []
    for i, entry in enumerate(campaigns):
        if not isinstance(entry, dict):
            raise ConfigValidationError(
                f"campaigns[{i}] must be a mapping, got {type(entry).__name__}")
        # Aliases resolve inside each layer BEFORE the layers merge. Merging
        # first let `defaults: {num_injections: 100}` beat an entry's own
        # `injections: 10` (and a defaults target_variable beat an entry's
        # target_symbol), the opposite of "an entry's own keys win".
        layers = [_canonical_layer(shared), _canonical_layer(defaults),
                  _canonical_layer(entry)]
        merged = {**layers[0], **layers[1], **layers[2]}
        from fim.core.configuration.includes import include_list
        included: List[str] = []
        for layer, where in ((entry, f"campaigns[{i}]"), (defaults, "defaults"),
                             (shared, "the batch file")):
            for item in include_list(layer, where):
                if base is not None and not os.path.isabs(os.path.expanduser(item)):
                    item = os.path.normpath(os.path.join(base, item))
                if item not in included:
                    included.append(item)
        merged.pop(_schema.INCLUDE_KEY, None)
        if included:
            merged[_schema.INCLUDE_KEY] = included
        try:
            _check_key_spelling(merged, f" in campaigns[{i}]")
        except ConfigValidationError as e:
            raise ConfigValidationError(f"campaigns[{i}]: {e}") from e
        out.append(merged)
    return out


def _canonical_layer(layer: Dict[str, Any]) -> Dict[str, Any]:
    """One batch layer with every accepted spelling mapped to its canonical
    key. Within a layer the canonical spelling wins if both appear."""
    out = dict(layer)
    for alias, canonical in {**_BATCH_ALIASES, **KEY_ALIASES}.items():
        if alias in out:
            value = out.pop(alias)
            out.setdefault(canonical, value)
    return out


def load_config(config_path: str, options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Load and validate a campaign configuration from a YAML file.

    Args:
        config_path: Path to the YAML configuration file.
        options: Command Options of this invocation (`--workers N` is
            {"num_workers": N}); each wins over the files for its Setting.

    Returns:
        The validated configuration, read-only.

    Raises:
        ConfigFileNotFoundError: If config file doesn't exist.
        ConfigValidationError: If config validation fails.
        ConfigError: If YAML parsing fails.
    """
    # One resolution of every Source, read once, with the Origin of each
    # value (fim/core/configuration/resolver.py).
    # A run that resolved its campaign already pinned that resolution:
    # every process of the run uses it, and an edit of the file
    # after the run started reaches none of them.
    from fim.core.configuration.resolver import pinned, resolve
    fixed = pinned(config_path, options)
    if fixed is not None:
        return fixed
    return resolve(config_path, options)


def apply_defaults(config: Dict[str, Any]) -> Dict[str, Any]:
    """
    Apply default values for missing optional fields.

    Args:
        config: Configuration dictionary.

    Returns:
        Configuration with defaults applied.
    """
    result = config.copy()

    # Friendly aliases: the per-benchmark fim.yaml and the batch campaign
    # file share one vocabulary. `fault:` is the canonical user-facing key
    # for "what to inject"; `section:` is sugar for a whole-section memory
    # window. Both normalise to the internal keys (`fault_target`,
    # `memory_start`/`memory_end`) before any other logic runs. Conflicts
    # (alias AND internal key both set to different values) are rejected by
    # the validator, not silently reconciled here.
    if result.get("fault") not in (None, "") and not result.get("fault_target"):
        result["fault_target"] = result["fault"]
    if result.get("section") not in (None, ""):
        # A section name fills both ends of the window; _resolve_section_end
        # turns the end into section_start + section_size.
        if "memory_start" not in result or result["memory_start"] is None:
            result["memory_start"] = result["section"]
        if "memory_end" not in result or result["memory_end"] is None:
            result["memory_end"] = result["section"]

    # The injection clock of a backend without an icount clock is timer
    # (gem5 counts instructions itself; a hardware board has no plugin).
    # It is a Derivation, made before the Records hash the configuration,
    # and a stated icount on such a backend is refused by validate_config.
    backend = str(result.get("simulator_backend") or "qemu")
    if result.get("injection_mode") is None and backend not in _schema.ICOUNT_BACKENDS:
        result["injection_mode"] = "timer"

    for key, default_value in DEFAULTS.items():
        if key not in result or result[key] is None:
            result[key] = default_value
        elif key == "results" and isinstance(default_value, dict):
            # Merge results config with defaults
            if isinstance(result[key], dict):
                merged_results = default_value.copy()
                merged_results.update(result[key])
                result[key] = merged_results

    # Schema: derive the canonical `fault_target` from the list form
    # `target_types` when only the latter is present, and
    # reconcile both when both are present.
    #
    # Precedence (matches _run_gem5_campaign at base_campaign.py:1077):
    #   1. explicit fault_target wins (already canonical)
    #   2. else target_types[0] is promoted to fault_target
    #   3. else default "register"
    #
    # When fault_target IS set but target_types isn't, mirror it back to
    # target_types as a single-element list so downstream code that
    # iterates target_types (validator, register/memory-specific
    # validation blocks) still sees the right value.
    has_ft = result.get("fault_target") not in (None, "")
    has_tt = isinstance(result.get("target_types"), list) and result["target_types"]
    if has_ft and not has_tt:
        result["target_types"] = [result["fault_target"]]
    elif has_tt and not has_ft:
        result["fault_target"] = result["target_types"][0]
    elif has_ft and has_tt:
        # Both present - fault_target wins. Override target_types[0]
        # silently (logged at debug level only; this is a YAML-author
        # mistake, not a runtime bug).
        if result["target_types"][0] != result["fault_target"]:
            result["target_types"] = [result["fault_target"]]
    # else: both missing - let the validator raise REQUIRED_FIELDS error

    # target_types as a list of cache levels IS the level sweep (a
    # Derivation).
    tt = result.get("target_types")
    cache_levels = ("cache_l1d", "cache_l1i", "cache_l2")
    if (isinstance(tt, list) and len(tt) > 1 and all(t in cache_levels for t in tt)
            and result.get("cache_level_sweep") is None):
        result["cache_level_sweep"] = [t.replace("cache_", "") for t in tt]

    # gem5 builds caches only for a non-Atomic CPU, and a Ruby run needs a
    # timing CPU too, so a cache, coherence or Ruby target runs
    # TimingSimpleCPU. It is a Derivation, made before the Golden Record
    # hashes the CPU, and a stated AtomicSimpleCPU on such a target is
    # refused by validate_config.
    if _gem5_needs_timing_cpu(result) and result.get("cpu_model") is None:
        from fim.core.gem5_launch import TIMING_CPU_MODEL
        result["cpu_model"] = TIMING_CPU_MODEL

    return result


def _gem5_needs_timing_cpu(config: Dict[str, Any]) -> bool:
    """A gem5 campaign whose target lives in a cache or in Ruby state, by
    what the configuration says (the binary name is a Machine Binding
    signal the launch still checks)."""
    backend = str(config.get("simulator_backend") or "qemu")
    if not backend.startswith("gem5"):
        return False
    from fim.core.gem5_launch import needs_cache_hierarchy
    ft = str(config.get("fault_target") or "")
    return needs_cache_hierarchy(ft, backend == "gem5-ruby" or ft.lower().startswith("ruby_"))


def validate_results_config(results: Dict[str, Any]) -> None:
    """
    Validate results configuration section.

    Args:
        results: Results configuration dictionary.

    Raises:
        ConfigValidationError: If validation fails.
    """
    if not isinstance(results, dict):
        raise ConfigValidationError("results must be a dictionary")

    # A misspelled field would be merged and never read, so the output it
    # names keeps its default for the whole campaign.
    for key in results:
        if (isinstance(key, str) and (key in _schema.RESULTS_FIELDS
                                      or key.startswith(_schema.ANNOTATION_PREFIX))):
            continue
        raise _unknown_key_error(f"results.{key}", "", sorted(
            f"results.{f}" for f in _schema.RESULTS_FIELDS))

    # Validate save_per_injection (boolean)
    save_per_injection = results.get("save_per_injection")
    if save_per_injection is not None:
        if not isinstance(save_per_injection, bool):
            raise ConfigValidationError("results.save_per_injection must be a boolean")

    # Validate save_uart_output (boolean)
    save_uart_output = results.get("save_uart_output")
    if save_uart_output is not None:
        if not isinstance(save_uart_output, bool):
            raise ConfigValidationError("results.save_uart_output must be a boolean")

    # Validate save_register_dump (boolean)
    save_register_dump = results.get("save_register_dump")
    if save_register_dump is not None:
        if not isinstance(save_register_dump, bool):
            raise ConfigValidationError("results.save_register_dump must be a boolean")

    # Validate save_observable_state (boolean)
    save_observable_state = results.get("save_observable_state")
    if save_observable_state is not None:
        if not isinstance(save_observable_state, bool):
            raise ConfigValidationError("results.save_observable_state must be a boolean")


def _validate_type_string(var_type: str, where: str) -> None:
    """
    Validate that a fim.yaml `type:` string parses to a known base type.

    Called from `validate_observable_outputs` for each variable. Catches
    typos, unsupported C constructs (structs, unions, bitfields), and
    unsupported qualifiers BEFORE the campaign starts running - instead
    of letting them surface as corrupted verdicts post-campaign.

    Args:
        var_type: The raw type string from fim.yaml (e.g. 'double[8]',
                  'volatile unsigned long', 'frobnicator_t').
        where: A YAML path used in the error message
               (e.g. 'observable_outputs.variables[2].type').

    Raises:
        ConfigValidationError: If `var_type` is empty, parses to an
            unknown base type, or contains a construct we don't support
            (struct/union/bitfield).
    """
    # Lazy import to keep observable_state out of the YAML-load hot path.
    from fim.analysis.observable_state import ObservableState, ObservableStateError

    if not var_type.strip():
        raise ConfigValidationError(
            f"{where} must be a non-empty type string "
            f"(e.g. 'int', 'double[8]', 'unsigned long')"
        )

    # Reject constructs we explicitly don't support yet - better to be
    # honest about the gap than to fall through.
    lowered = var_type.lower()
    for unsupported, hint in (
        ('struct', 'unpack the struct into individual scalar observables'),
        ('union', 'unions are not supported - observe a specific member'),
        (':', 'bitfields are not supported (the colon syntax `unsigned x : 3`)'),
    ):
        if unsupported in lowered:
            raise ConfigValidationError(
                f"{where}={var_type!r} uses an unsupported C construct "
                f"({unsupported!r}). {hint}."
            )

    # Try to parse a zero-buffer of the implied size to surface unknown
    # base types. We don't care about the resulting value - we just want
    # the parser's "unknown type" check to fire here, where the user can
    # fix the YAML, instead of after the campaign has burned an hour.
    normalised = ObservableState._normalise_type(var_type)
    if '*' in normalised:
        # Pointer types are always valid (parser handles them generically).
        return

    if '[' in normalised and ']' in normalised:
        base_type, _dims = ObservableState._split_array_type(normalised)
    else:
        base_type = normalised

    if base_type not in ObservableState._BASE_TYPE_TABLE:
        # Surface the same message the parser would, but earlier and with
        # the YAML path.
        valid = sorted(ObservableState._BASE_TYPE_TABLE.keys())
        raise ConfigValidationError(
            f"{where}={var_type!r}: unknown base type {base_type!r}. "
            f"Add it to ObservableState._BASE_TYPE_TABLE or pick from "
            f"the allowed list. Allowed scalars: {valid}"
        )


def validate_observable_outputs(observable_outputs: Dict[str, Any]) -> None:
    """
    Validate observable_outputs configuration section.

    Args:
        observable_outputs: Observable outputs configuration dictionary.

    Raises:
        ConfigValidationError: If validation fails.
    """
    if not isinstance(observable_outputs, dict):
        raise ConfigValidationError("observable_outputs must be a dictionary")

    # Validate comparison mode (optional, defaults to "exact")
    comparison = observable_outputs.get("comparison", "exact")
    if not isinstance(comparison, str):
        raise ConfigValidationError("observable_outputs.comparison must be a string")
    if comparison not in VALID_COMPARISON_MODES:
        raise ConfigValidationError(
            f"Invalid comparison mode '{comparison}'. "
            f"Valid values: {', '.join(sorted(VALID_COMPARISON_MODES))}"
        )

    # At least one of 'variables' or 'memory_regions' must be present
    variables = observable_outputs.get("variables")
    memory_regions = observable_outputs.get("memory_regions")

    if variables is None and memory_regions is None:
        raise ConfigValidationError(
            "observable_outputs must contain at least one of 'variables' or 'memory_regions'"
        )

    # Validate variables section (if present)
    if variables is not None:
        if not isinstance(variables, list):
            raise ConfigValidationError("observable_outputs.variables must be a list")

        if len(variables) == 0:
            raise ConfigValidationError("observable_outputs.variables must not be empty")

        for i, var in enumerate(variables):
            if not isinstance(var, dict):
                raise ConfigValidationError(
                    f"observable_outputs.variables[{i}] must be a dictionary"
                )

            # Name is required
            name = var.get("name")
            if name is None:
                raise ConfigValidationError(
                    f"observable_outputs.variables[{i}] must have 'name' field"
                )
            if not isinstance(name, str) or not name.strip():
                raise ConfigValidationError(
                    f"observable_outputs.variables[{i}].name must be a non-empty string"
                )

            # Type is optional (string). When present, it must parse to a
            # base type our ObservableState parser recognises - otherwise
            # we'd silently fall through to the int fallback and report
            # corrupted verdicts.
            var_type = var.get("type")
            if var_type is not None:
                if not isinstance(var_type, str):
                    raise ConfigValidationError(
                        f"observable_outputs.variables[{i}].type must be a string"
                    )
                _validate_type_string(
                    var_type,
                    where=f"observable_outputs.variables[{i}].type"
                )

            # Tolerance is optional (for floating point comparison)
            tolerance = var.get("tolerance")
            if tolerance is not None:
                if not isinstance(tolerance, (int, float)):
                    raise ConfigValidationError(
                        f"observable_outputs.variables[{i}].tolerance must be a number"
                    )
                if tolerance < 0:
                    raise ConfigValidationError(
                        f"observable_outputs.variables[{i}].tolerance must be non-negative"
                    )

    # Validate memory_regions section (if present)
    if memory_regions is not None:
        if not isinstance(memory_regions, list):
            raise ConfigValidationError("observable_outputs.memory_regions must be a list")

        if len(memory_regions) == 0:
            raise ConfigValidationError("observable_outputs.memory_regions must not be empty")

        for i, region in enumerate(memory_regions):
            if not isinstance(region, dict):
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}] must be a dictionary"
                )

            # Address is required
            address = region.get("address")
            if address is None:
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}] must have 'address' field"
                )

            # Validate address format (int, hex string)
            if isinstance(address, str):
                try:
                    int(address, 0)  # Supports 0x prefix for hex
                except ValueError:
                    raise ConfigValidationError(
                        f"observable_outputs.memory_regions[{i}].address '{address}' "
                        "is not a valid integer or hex string"
                    )
            elif not isinstance(address, int):
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}].address must be an integer or hex string"
                )

            # Size is required
            size = region.get("size")
            if size is None:
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}] must have 'size' field"
                )
            if not isinstance(size, int) or size <= 0:
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}].size must be a positive integer"
                )

            # Name is required
            name = region.get("name")
            if name is None:
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}] must have 'name' field"
                )
            if not isinstance(name, str) or not name.strip():
                raise ConfigValidationError(
                    f"observable_outputs.memory_regions[{i}].name must be a non-empty string"
                )


# Which optional keys belong to which fault family. A key set while a
# different family is active is almost always a copy/paste leftover, so the
# validator names it instead of ignoring it. Keys common to every campaign
# (n, seed, timeout, observable_outputs, bit_width, fault_model, ...) are
# never family-specific and are not listed here.
_REGISTER_KEYS = set(_schema.family_keys("register"))
# memory_access_size is intentionally omitted: it carries a default, so it is
# present on every config and is not a reliable signal of "memory" intent.
_MEMORY_KEYS = set(_schema.family_keys("memory"))
_CACHE_KEYS = set(_schema.family_keys("cache"))
_FLOP_KEYS = set(_schema.family_keys("flop"))


def _family_of(fault_target: str) -> str:
    """Group a fault_target into a family for key-isolation checks."""
    if fault_target == "register":
        return "register"
    if fault_target == "memory":
        return "memory"
    if fault_target == "flop":
        return "flop"
    if fault_target.startswith("cache_") or fault_target.startswith("ecc_parity_"):
        return "cache"
    # dram, phys_reg, rob, lsq, rename_map, branch_pred, tlb, ruby_*:
    # no per-family extra keys to police today.
    return "other"


def _check_target_key_isolation(config: Dict[str, Any], target_type) -> None:
    """
    Reject keys that belong to a fault family other than the active one.

    One campaign injects one kind of fault. Mixing register/memory/cache
    keys in a single config is a mistake; for several fault types use a
    batch campaign file (one entry per fault), which a Server runs.
    """
    if not isinstance(target_type, str) or not target_type:
        return
    family = _family_of(target_type)
    allowed = {
        "register": _REGISTER_KEYS,
        "memory": _MEMORY_KEYS,
        "cache": _CACHE_KEYS,
        "flop": _FLOP_KEYS,
        "other": set(),
    }[family]

    foreign = (_REGISTER_KEYS | _MEMORY_KEYS | _CACHE_KEYS | _FLOP_KEYS) - allowed
    present = [k for k in foreign if config.get(k) not in (None, "")]
    if present:
        raise ConfigValidationError(
            f"fault: {target_type} does not use these keys: "
            f"{', '.join(sorted(present))}. One campaign = one fault type; "
            f"for several, use a batch campaign file with one entry each, submitted to a Server."
        )


# Keys the framework reads somewhere (core, server, the SDK build through
# the Build Invocation). A near-miss spelling of one is refused, since it
# would silently run the campaign with the default (`injection_mod:
# breakpoint` would run as icount). Any other key outside this list is
# read by nothing, so the loader warns that it is ignored.
# tests/artifacts/test_config_key_contract.py holds every key here to a
# consumer, or to INERT_KEYS / KEY_ALIASES.
KNOWN_CONFIG_KEYS = _schema.ACCEPTED_KEYS

# Keys whose value must be a real YAML boolean. A quoted 'false' is a
# non-empty string, which every `if config.get(...)` reads as True.
_BOOL_KEYS = _schema.BOOL_KEYS

# Keys whose value must be an integer when present (not a bool, float or
# numeric string: several readers use the raw value without int()).
_INT_KEYS = _schema.INT_KEYS


def _unknown_key_error(key: str, where: str, candidates) -> ConfigValidationError:
    import difflib
    from fim import __version__
    close = difflib.get_close_matches(key, candidates, n=1, cutoff=0.85)
    hint = f" Did you mean '{close[0]}'?" if close else ""
    return ConfigValidationError(
        f"unknown key '{key}'{where}: hfim {__version__} has no setting of "
        f"that name, so the campaign would not do what the file asks.{hint} "
        f"A note for people goes under a key that starts with "
        f"'{_schema.ANNOTATION_PREFIX}'.")


def _check_key_spelling(config: Dict[str, Any], where: str = "") -> None:
    """Refuse every key that is no Setting, alias or Retired Key (a campaign
    that names a key this core does not know asks for behaviour this core
    will not give). Keys starting with `_` are Run Facts; keys starting with
    `x_` are annotations and are kept."""
    for key in config:
        if (not isinstance(key, str) or key in KNOWN_CONFIG_KEYS or key.startswith("_")
                or key.startswith(_schema.ANNOTATION_PREFIX) or key == _schema.INCLUDE_KEY):
            continue
        raise _unknown_key_error(key, where, KNOWN_CONFIG_KEYS)


def _check_backend(config: Dict[str, Any], origin: Optional[Dict[str, str]] = None) -> None:
    """A Setting stated for a backend that will not act on it
    is refused when it changes results, and dropped with a warning when it is
    Neutral. Applied to the keys the files state, before defaults."""
    backend = str(config.get("simulator_backend") or "qemu")
    for key in list(config):
        s = _schema.BY_KEY.get(key) if isinstance(key, str) else None
        if s is None or s.backends is None or backend in s.backends:
            continue
        value = config.get(key)
        # A value that asks for nothing (empty, false, or the default) does
        # nothing on any backend: `serial_pty: false` on gem5 is not refused.
        if value in (None, "", [], {}) or value is False or (
                s.has_default and value == s.default):
            continue
        where = f" (from {origin[key]})" if origin and key in origin else ""
        msg = (f"{key}{where} applies to the {', '.join(sorted(s.backends))} backend, "
               f"and this campaign runs on {backend}, which would ignore it.")
        if s.group is _schema.Group.NEUTRAL:
            warnings.warn(msg + " It is dropped.", stacklevel=3)
            config.pop(key)
        else:
            raise ConfigValidationError(
                msg + " Remove it, or for several backends use a batch file with "
                "the backend's keys in its own entry.")


def _check_operator_overrides(config: Dict[str, Any],
                              origin: Optional[Dict[str, str]] = None) -> None:
    """An Operator Override that disagrees with a value the
    campaign (or a file it includes) states for a result-changing Setting
    is a conflict, refused with both named. When none states one, the
    override applies (build.sh reads it). `origin` names the included file
    a value came from."""
    for var in _schema.VARIABLES:
        if var.kind != "override" or not var.setting:
            continue
        s = _schema.BY_KEY[var.setting]
        if s.group is _schema.Group.NEUTRAL:
            continue
        env = os.environ.get(var.name)
        value = config.get(s.key)
        if not env or value in (None, ""):
            continue
        norm = (lambda v: str(v).strip().lstrip("-")) if s.key == "build_optflag" else str
        if norm(value) != norm(env):
            source = (origin or {}).get(s.key) or "the campaign"
            raise ConfigValidationError(
                f"{var.name}={env} in the environment disagrees with "
                f"{s.key}: {value} in {source}. One run has one value: unset "
                f"{var.name}, or change {s.key}.")


def _check_scalar_types(config: Dict[str, Any]) -> None:
    for key in _BOOL_KEYS:
        if key in config and config[key] is not None and not isinstance(config[key], bool):
            raise ConfigValidationError(
                f"{key} must be true or false, got {config[key]!r} "
                f"(a quoted string is always read as true)")
    for key in _INT_KEYS:
        v = config.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
            raise ConfigValidationError(
                f"{key} must be an integer, got {v!r}")


# Keys that only shape a firmware boot (firmware_path set: the board's own
# firmware boots the program). Without one, QEMU loads the ELF with -kernel
# and never reads them.
FIRMWARE_BOOT_KEYS = _schema.FIRMWARE_BOOT_KEYS


def _check_boot_mode(config: Dict[str, Any]) -> None:
    """Refuse a QEMU key the chosen boot never reads, instead of running
    the campaign as if it had been honoured."""
    def given(key):
        return config.get(key) not in (None, "")
    if not given("firmware_path"):
        stray = [k for k in FIRMWARE_BOOT_KEYS if given(k)]
        if stray:
            raise ConfigValidationError(
                f"{', '.join(stray)} only apply to a firmware boot, and this "
                f"campaign sets no firmware_path: QEMU loads the ELF with "
                f"-kernel and would ignore {'it' if len(stray) == 1 else 'them'}.")
    elif given("qemu_cpu"):
        raise ConfigValidationError(
            "qemu_cpu has no effect on a firmware boot (firmware_path): the "
            "machine (qemu_machine) defines its own cores and QEMU is started "
            "without -cpu. Remove qemu_cpu.")


def refuse_unenforced_budget(factor, backend: str, config=None) -> None:
    """Refuse hang_icount_factor on a backend whose controller does not stop
    a run at the instruction budget for this configuration: it would run
    without the cutoff."""
    if factor is None:
        return
    from fim.core import controller_class
    try:
        cls = controller_class(backend)
    except ImportError:
        cls = None  # the backend's own check names the missing package
    if cls is None or cls.enforces_instruction_budget_for(config or {}):
        return
    raise ConfigValidationError(
        f"hang_icount_factor: {factor} needs a backend that stops a run at "
        f"an instruction budget (QEMU in icount mode, OVP, RTL, a gem5 full-system "
        f"gem5_platform). This {backend} "
        f"campaign would run without the cutoff. Remove hang_icount_factor; "
        f"timeout still bounds every run.")


def refuse_flop_off_rtl(config: Dict[str, Any]) -> None:
    """fault: flop is a state element of an RTL design: no other backend
    has one."""
    backend = str(config.get("simulator_backend") or "qemu")
    types = config.get("target_types") or []
    if isinstance(types, str):
        types = [types]
    if backend != "rtl" and "flop" in [config.get("fault"), config.get("fault_target"), *types]:
        raise ConfigValidationError(
            f"fault: flop exists only on simulator_backend: rtl (a flip-flop of a verilated "
            f"design); this campaign runs on {backend}. For the core's registers here, use "
            f"fault: register with target_registers.")


def _refuse_gdb_float_targets(config: Dict[str, Any], backend: str,
                              target_registers: Any, auto_flag: bool) -> None:
    """Arm and AArch64 float registers on a backend that writes through GDB
    (fim/utils/gdb_floats.py). The architecture is the stated ELF's, else the
    stated `arch`; when neither says, setup() checks again with the ELF it
    resolved."""
    from fim.utils.gdb_floats import GDB_BACKENDS, float_target_refusal
    if backend not in GDB_BACKENDS:
        return
    arch = None
    if config.get("elf_path") and os.path.isfile(str(config["elf_path"])):
        from fim.utils.elf_parser import detect_elf_arch
        arch = detect_elf_arch(str(config["elf_path"])).get("name")
    auto = auto_flag or (isinstance(target_registers, str)
                         and target_registers.strip().lower() == "auto")
    refusal = float_target_refusal(
        arch or config.get("arch") or None, target_registers,
        include_floats=auto and config.get("include_floats") is True)
    if refusal:
        raise ConfigValidationError(f"target_registers: {refusal}")


def validate_config(config: Dict[str, Any]) -> None:
    """
    Validate campaign configuration.

    Args:
        config: Configuration dictionary to validate.

    Raises:
        ConfigValidationError: If validation fails.
    """
    # Check required fields
    missing_fields = REQUIRED_FIELDS - set(config.keys())
    if missing_fields:
        raise ConfigValidationError(
            f"Missing required fields: {', '.join(sorted(missing_fields))}"
        )

    # Validate benchmark
    benchmark = config.get("benchmark")
    if not isinstance(benchmark, str) or not benchmark.strip():
        raise ConfigValidationError("benchmark must be a non-empty string")

    _check_scalar_types(config)
    _check_boot_mode(config)

    backend = str(config.get("simulator_backend") or "qemu")
    outputs = config.get("observable_outputs")
    if outputs is not None:
        validate_observable_outputs(outputs)
        if backend not in _schema.QEMU and (
                outputs.get("record_at_injection") or
                any(v.get("record_at_injection") for v in outputs.get("variables") or [])):
            raise ConfigValidationError(
                f"record_at_injection requires QEMU. This campaign runs on {backend}.")

    refuse_flop_off_rtl(config)
    if config.get("injection_mode") == "icount" and backend not in _schema.ICOUNT_BACKENDS:
        raise ConfigValidationError(
            f"injection_mode: icount needs the QEMU icount plugin; the {backend} "
            f"backend has no instruction-count clock. Use timer (the default here) "
            f"or breakpoint.")
    if backend == "hardware" and config.get("num_workers") not in (None, 0, 1):
        raise ConfigValidationError(
            f"num_workers: {config.get('num_workers')} is not supported on hardware; a station "
            f"is one physical board and the campaign runs its faults in order (num_workers: 1).")
    if backend == "ovp":
        # The whole OVP plan is checked here, before anything is built or run.
        from fim.core.ovp_plan import PlanRefused, check_config
        try:
            check_config(config)
        except PlanRefused as e:
            raise ConfigValidationError(str(e)) from None
    if backend == "rtl":
        # The whole RTL plan is checked here, before anything is built or run.
        from fim.core.rtl_plan import PlanRefused as RTLPlanRefused, check_config as rtl_check
        try:
            rtl_check(config)
        except RTLPlanRefused as e:
            raise ConfigValidationError(str(e)) from None

    # A campaign names a simulator package or a binary path, not both: the
    # campaign, the golden and the Records could each pick a different one
    # of the two.
    if config.get("simulator"):
        both = [k for k in ("qemu_path", "gem5_binary") if config.get(k)]
        if both:
            raise ConfigValidationError(
                f"simulator: {config.get('simulator')!r} and {both[0]}: name the same "
                f"simulator twice. Keep the package, or replace it with {both[0]} "
                f"for a simulator built by hand.")

    if config.get("cpu_model") == "AtomicSimpleCPU" and _gem5_needs_timing_cpu(config):
        raise ConfigValidationError(
            f"cpu_model: AtomicSimpleCPU cannot reach target {config.get('fault_target')!r}: "
            f"gem5 builds no caches for an Atomic CPU and Atomic never touches Ruby "
            f"state. Leave cpu_model unstated (TimingSimpleCPU) or name a timing CPU.")

    # comparison_mode: its value domain is declared, so a value other than
    # `strict` or `normalized` is refused rather than run as normalized.
    mode = config.get("comparison_mode")
    if mode is not None and mode not in _schema.choices("comparison_mode"):
        raise ConfigValidationError(
            f"comparison_mode must be one of "
            f"{', '.join(sorted(_schema.choices('comparison_mode')))}, got {mode!r}")

    # Validate seed (bool is an int subclass: `seed: true` is not a seed)
    seed = config.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int) or seed < 0:
        raise ConfigValidationError("seed must be a non-negative integer")

    # Validate num_injections
    num_injections = config.get("num_injections")
    if (isinstance(num_injections, bool) or not isinstance(num_injections, int)
            or num_injections <= 0):
        raise ConfigValidationError("num_injections must be a positive integer")

    # Validate the canonical fault_target FIRST so any
    # error message names the canonical key. apply_defaults() may
    # have synthesised it from target_types[0]; we validate against
    # the unified taxonomy regardless of how it got here.
    fault_target = config.get("fault_target")
    if fault_target is not None:
        if not isinstance(fault_target, str) or not fault_target.strip():
            raise ConfigValidationError(
                "fault_target must be a non-empty string"
            )
        if fault_target in _schema.REFUSED_TARGETS:
            raise ConfigValidationError(_schema.REFUSED_TARGETS[fault_target])
        if fault_target not in VALID_FAULT_TARGETS:
            raise ConfigValidationError(
                f"Invalid fault_target '{fault_target}'. "
                f"Valid values: {', '.join(sorted(VALID_FAULT_TARGETS))}"
            )

    # Reject conflicting aliases up front: the friendly `fault:` / `section:`
    # keys are sugar, so setting them to a value that disagrees with the
    # internal key they map to is a mistake, not something to silently
    # reconcile. (apply_defaults only fills the internal key when it was
    # empty, so a disagreement here means the author set both by hand.)
    if config.get("fault") not in (None, "") and fault_target is not None:
        if config["fault"] != fault_target:
            raise ConfigValidationError(
                f"'fault: {config['fault']}' conflicts with "
                f"'fault_target: {fault_target}'. Use one (prefer 'fault')."
            )
    if config.get("section") not in (None, ""):
        sec = config["section"]
        ms = config.get("memory_start")
        me = config.get("memory_end")
        if (ms is not None and ms != sec) or (me is not None and me != sec):
            raise ConfigValidationError(
                f"'section: {sec}' conflicts with explicit memory_start/"
                f"memory_end. Use 'section' for a whole section, or "
                f"memory_start/memory_end for an address range, not both."
            )

    # Validate target_types (the list form - apply_defaults() has
    # already synthesised it from fault_target if needed). Kept for
    # compatibility; YAML should use fault_target.
    target_types = config.get("target_types")
    if not isinstance(target_types, list) or len(target_types) == 0:
        raise ConfigValidationError("target_types must be a non-empty list")

    for target_type in target_types:
        if target_type in _schema.REFUSED_TARGETS:
            raise ConfigValidationError(_schema.REFUSED_TARGETS[target_type])
        if target_type not in VALID_TARGET_TYPES:
            raise ConfigValidationError(
                f"Invalid target_type '{target_type}'. "
                f"Valid values: {', '.join(sorted(VALID_TARGET_TYPES))}"
            )

    # Cross-target guard: keys that belong to a fault family other than the
    # active one are almost always copy/paste leftovers. Rather than ignore
    # them silently (which hides config mistakes), name the offender. One
    # campaign injects one kind of fault; for several, use a batch file
    # (a Server runs those).
    # target_types[0] is authoritative here (it is what the per-target
    # blocks below key off and what apply_defaults keeps in sync with
    # fault_target).
    _check_target_key_isolation(config, target_type=target_types[0])

    # Validate register-specific fields
    if "register" in target_types:
        target_registers = config.get("target_registers")
        auto_flag = config.get("auto_registers", False)
        if not isinstance(auto_flag, bool):
            raise ConfigValidationError("auto_registers must be a boolean")
        _refuse_gdb_float_targets(config, backend, target_registers, auto_flag)

        # auto_registers: true selects the ELF-autodetected GPR pool.
        # target_registers is then optional -- if given (a list) it is unioned
        # in as extras; if absent, the pool alone is used. include_int/
        # include_floats tune the pool. Without auto_registers, target_registers
        # is required (string 'auto' is an accepted alias, or a non-empty
        # list).
        if auto_flag:
            include_int = config.get("include_int", True)
            include_floats = config.get("include_floats", False)
            if not isinstance(include_int, bool):
                raise ConfigValidationError("include_int must be a boolean")
            if not isinstance(include_floats, bool):
                raise ConfigValidationError("include_floats must be a boolean")
            if not include_int and not include_floats:
                raise ConfigValidationError(
                    "auto_registers: true with include_int=false and "
                    "include_floats=false selects no registers; enable at least one"
                )
            if target_registers is not None:
                if not isinstance(target_registers, list):
                    raise ConfigValidationError(
                        "with auto_registers: true, target_registers (if given) "
                        "must be a list of extra register names"
                    )
                if len(target_registers) == 0:
                    raise ConfigValidationError(
                        "target_registers must be a non-empty list (or omit it "
                        "to use the auto pool alone)"
                    )
        elif target_registers is None:
            raise ConfigValidationError(
                "target_registers is required when target_types includes "
                "'register' (or set auto_registers: true)"
            )
        # `auto` (string) is the autodetect sentinel. The explicit
        # form is a non-empty list of register names.
        elif isinstance(target_registers, str):
            if target_registers.lower() != "auto":
                raise ConfigValidationError(
                    "target_registers string form must be 'auto'; "
                    "otherwise give a non-empty list of register names"
                )
            include_int = config.get("include_int", True)
            include_floats = config.get("include_floats", False)
            if not isinstance(include_int, bool):
                raise ConfigValidationError("include_int must be a boolean")
            if not isinstance(include_floats, bool):
                raise ConfigValidationError("include_floats must be a boolean")
            if not include_int and not include_floats:
                raise ConfigValidationError(
                    "target_registers: auto with include_int=false and "
                    "include_floats=false selects no registers; enable at least one"
                )
        elif isinstance(target_registers, list):
            if len(target_registers) == 0:
                raise ConfigValidationError("target_registers must be a non-empty list")
        else:
            raise ConfigValidationError(
                "target_registers must be 'auto' or a non-empty list of register names"
            )

    # Validate memory-specific fields
    if "memory" in target_types:
        memory_start = config.get("memory_start")
        memory_end = config.get("memory_end")
        target_variable = config.get("target_variable")

        # target_variable names a data symbol whose [addr, addr+st_size) range
        # is resolved from the ELF at setup(): it supplies the range itself,
        # so memory_start/memory_end are not required when it is set.
        # memory_random_fallback: gem5's injector draws a word anywhere in
        # the simulated DRAM, so a gem5 campaign needs no range (setup()
        # resolves none); one given anyway is still checked. No other
        # backend implements the fallback, so elsewhere the range stays
        # required and a config missing it fails here, not per injection.
        fallback = (config.get("memory_random_fallback") is True
                    and str(config.get("simulator_backend") or "qemu").startswith("gem5"))
        if target_variable is not None:
            if not isinstance(target_variable, str) or not target_variable:
                raise ConfigValidationError(
                    "target_variable must be a non-empty symbol name string"
                )
        elif not (fallback and memory_start is None and memory_end is None):
            if memory_start is None:
                raise ConfigValidationError(
                    "memory_start is required when target_types includes 'memory' "
                    "(or set target_variable to a data symbol name)"
                )
            if memory_end is None:
                raise ConfigValidationError(
                    "memory_end is required when target_types includes 'memory' "
                    "(or set target_variable to a data symbol name)"
                )

        # When target_variable supplies the range, skip the start/end checks.
        if target_variable is not None:
            memory_start = None
            memory_end = None

        # Validate memory addresses (can be int, hex string, or section name).
        # Skipped when target_variable supplies the range (start/end are None)
        # and when the random fallback names none.
        if target_variable is None and not (
                fallback and memory_start is None and memory_end is None):
            if isinstance(memory_start, str) and not memory_start.startswith("."):
                # Hex string
                try:
                    memory_start_int = int(memory_start, 0)
                except ValueError:
                    raise ConfigValidationError(
                        f"memory_start '{memory_start}' is not a valid integer or hex string"
                    )
            elif isinstance(memory_start, int):
                memory_start_int = memory_start
            elif isinstance(memory_start, str):
                # Section name - will be resolved later
                memory_start_int = None
            else:
                raise ConfigValidationError(
                    "memory_start must be an integer, hex string, or section name"
                )

            if isinstance(memory_end, str) and not memory_end.startswith("."):
                try:
                    memory_end_int = int(memory_end, 0)
                except ValueError:
                    raise ConfigValidationError(
                        f"memory_end '{memory_end}' is not a valid integer or hex string"
                    )
            elif isinstance(memory_end, int):
                memory_end_int = memory_end
            elif isinstance(memory_end, str):
                memory_end_int = None
            else:
                raise ConfigValidationError(
                    "memory_end must be an integer, hex string, or section name"
                )

            # Validate range if both are integers
            if memory_start_int is not None and memory_end_int is not None:
                if memory_end_int <= memory_start_int:
                    raise ConfigValidationError(
                        f"memory_end ({memory_end_int:#x}) must be greater than "
                        f"memory_start ({memory_start_int:#x})"
                    )

        # Validate memory_access_size
        memory_access_size = config.get("memory_access_size", DEFAULT_MEMORY_ACCESS_SIZE)
        if memory_access_size not in VALID_MEMORY_SIZES:
            raise ConfigValidationError(
                f"memory_access_size must be one of {sorted(VALID_MEMORY_SIZES)}"
            )

        explicit_bw = config.get("bit_width")
        access_bits = 8 * int(memory_access_size)
        if explicit_bw is not None:
            # A memory fault is the memory_access_size bytes at its address
            # on every backend (faultlist_builder.fault_draw_width). A stated
            # bit_width is checked as written, never clamped: one of the
            # valid widths, and no wider than the access, which it cannot
            # widen (one campaign faults one target type, so a wider value
            # would bound nothing and be recorded as a width no fault has).
            if isinstance(explicit_bw, bool) or int(explicit_bw) not in VALID_BIT_WIDTHS:
                raise ConfigValidationError(
                    f"bit_width must be one of {sorted(VALID_BIT_WIDTHS)}, got {explicit_bw!r}"
                )
            if int(explicit_bw) > access_bits:
                raise ConfigValidationError(
                    f"bit_width={explicit_bw} is wider than a memory fault: with "
                    f"memory_access_size={memory_access_size} a memory fault is "
                    f"{memory_access_size} byte(s), bits 0-{access_bits - 1}. Leave "
                    f"bit_width unset, set it to {access_bits} or less, or raise "
                    f"memory_access_size to fault a wider word."
                )

    # Validate fault_model
    fault_model = config.get("fault_model")
    if fault_model not in VALID_FAULT_MODELS:
        raise ConfigValidationError(
            f"Invalid fault_model '{fault_model}'. "
            f"Valid values: {', '.join(sorted(VALID_FAULT_MODELS))}"
        )

    # Cache richness: optional per-set/way/bit targeting.
    # When provided, the values must be non-negative integers. Range
    # validation against the active board's cache geometry happens in
    # CacheCampaign.__init__ where the board YAML has been loaded.
    fault_target = config.get("fault_target", "")
    cache_set = config.get("cache_set")
    cache_way = config.get("cache_way")
    cache_level_sweep = config.get("cache_level_sweep")
    if cache_set is not None:
        if not isinstance(cache_set, int) or cache_set < 0:
            raise ConfigValidationError(
                f"cache_set must be a non-negative integer, got {cache_set!r}"
            )
        # Family isolation (cache_set only with cache_*/ecc_parity_*) is
        # enforced uniformly by _check_target_key_isolation() above.
    if cache_way is not None:
        if not isinstance(cache_way, int) or cache_way < 0:
            raise ConfigValidationError(
                f"cache_way must be a non-negative integer, got {cache_way!r}"
            )
    if cache_level_sweep is not None:
        if not isinstance(cache_level_sweep, list) or not cache_level_sweep:
            raise ConfigValidationError(
                f"cache_level_sweep must be a non-empty list, got "
                f"{cache_level_sweep!r}"
            )
        for lvl in cache_level_sweep:
            if lvl not in ("l1d", "l1i", "l2"):
                raise ConfigValidationError(
                    f"cache_level_sweep entries must be l1d/l1i/l2, got {lvl!r}"
                )

    # Multi-bit fault model. multi_bit_count > 1 instructs
    # the faultlist generator to pick N distinct bit positions per
    # injection and OR them into the fault_mask. Architecture-agnostic;
    # works on register, memory, and cache_* targets.
    multi_bit_count = config.get("multi_bit_count")
    if multi_bit_count is not None:
        if not isinstance(multi_bit_count, int) or multi_bit_count < 1:
            raise ConfigValidationError(
                f"multi_bit_count must be a positive integer, got "
                f"{multi_bit_count!r}"
            )
        bw = derived_bit_width(config)
        if multi_bit_count > bw:
            raise ConfigValidationError(
                f"multi_bit_count={multi_bit_count} exceeds "
                f"bit_width={bw}"
            )

    # DRAM physics fault model. Enum is the same as the
    # FIMController.dram_error_model Param enum.
    dram_error_model = config.get("dram_error_model")
    if dram_error_model is not None:
        valid_dram_models = {
            "none", "single_bit", "multi_bit", "row", "retention",
        }
        if dram_error_model not in valid_dram_models:
            raise ConfigValidationError(
                f"dram_error_model must be one of {sorted(valid_dram_models)}, "
                f"got {dram_error_model!r}"
            )

    # Cross-Setting Rules: the gem5 injector reads these only with a DRAM
    # error model (and the count and row size only with their own model);
    # stated without it they would be accepted and ignored, so they are
    # refused.
    model = dram_error_model if dram_error_model not in (None, "none") else None
    for key, needs in (("dram_ecc_enabled", None), ("dram_multi_bit_count", "multi_bit"),
                       ("dram_row_size", "row")):
        value = config.get(key)
        if value in (None, False):
            continue
        if model is None or (needs and model != needs):
            want = f"dram_error_model: {needs}" if needs else "a dram_error_model"
            raise ConfigValidationError(
                f"{key} acts only with {want}; this campaign "
                f"{'sets none' if model is None else 'uses ' + model}, so gem5 would ignore it.")

    # The Ruby injection script takes no DRAM option, so each fault there is
    # one flipped bit without ECC.
    if (config.get("fault_target") == "dram"
            and config.get("simulator_backend") == "gem5-ruby"):
        for key, stated in (("dram_error_model", model not in (None, "single_bit")),
                            ("dram_ecc_enabled", bool(config.get("dram_ecc_enabled")))):
            if stated:
                raise ConfigValidationError(
                    f"{key}: {str(config[key]).lower()} does not reach the injector on "
                    f"gem5-ruby, where a dram fault is always one flipped bit without "
                    f"ECC; use simulator_backend: gem5.")

    # Fault persistence. Enum on FIMController.
    fault_persistence = config.get("fault_persistence")
    if fault_persistence is not None:
        if fault_persistence not in {"transient", "permanent"}:
            raise ConfigValidationError(
                f"fault_persistence must be 'transient' or 'permanent', "
                f"got {fault_persistence!r}"
            )
        # Only the gem5, OVP and RTL injectors re-apply a fault (OVP and
        # RTL: stuck-at; RTL takes only permanent, rtl_plan.check_config).
        # On QEMU the bit is written once and
        # the program's next store erases it, so a "permanent" campaign
        # would silently measure a transient one.
        backend = str(config.get("simulator_backend") or "qemu")
        if fault_persistence == "permanent" and not (backend.startswith("gem5")
                                                     or backend in ("ovp", "rtl")):
            raise ConfigValidationError(
                "fault_persistence: permanent is only implemented on gem5, OVP and RTL; "
                f"the {'QEMU' if backend == 'qemu' else backend} backend writes the fault "
                "once (transient)")
        # The gem5 injector (on Ruby too, where a register fault goes to
        # CPU 0) re-applies a fault only to an integer or float register,
        # after every committed instruction. Anything else would be written
        # once and reported as permanent, and a flip applied again and
        # again toggles the bit instead of holding it.
        if fault_persistence == "permanent" and backend.startswith("gem5"):
            held = ({config.get("fault_target")} | set(config.get("target_types") or [])) - {None}
            if held - {"register"}:
                raise ConfigValidationError(
                    f"fault_persistence: permanent on gem5 holds only fault: register, "
                    f"not {', '.join(sorted(held - {'register'}))}, which gem5 writes once; "
                    f"use fault: register or fault_persistence: transient")
            if not str(fault_model).startswith("stuck_at_"):
                raise ConfigValidationError(
                    f"fault_persistence: permanent on gem5 needs fault_model: stuck_at_0 or "
                    f"stuck_at_1; {fault_model} would flip the bit again after every "
                    f"instruction instead of holding it")

    # An OVP-native permanent model.
    if config.get("ovp_permanent_model") not in (None, ""):
        if str(config.get("simulator_backend") or "qemu") != "ovp":
            raise ConfigValidationError(
                "ovp_permanent_model is an OVP-native permanent model (inverted_cell); "
                "it is read only with simulator_backend: ovp.")
        if config.get("ovp_permanent_model") != "inverted_cell":
            raise ConfigValidationError(
                f"ovp_permanent_model: {config.get('ovp_permanent_model')!r} (inverted_cell)")

    # A CSR fault target exists on OVP only.
    targets = set(config.get("target_types") or []) | {config.get("fault_target")}
    if "csr" in targets and str(config.get("simulator_backend") or "qemu") != "ovp":
        raise ConfigValidationError(
            "target_types: csr (a control and status register) is injected only by the "
            "OVP backend (simulator_backend: ovp); QEMU and gem5 have no CSR fault target")

    # Cache ECC opt-in. Mirrors the DRAM ECC oracle shape on the cache
    # injection path. Default off keeps campaigns without ECC
    # reproducible; ECC-on campaigns produce a measurable SDC delta on
    # cache_l1d/l1i/l2 targets.
    cache_ecc_enabled = config.get("cache_ecc_enabled")
    if cache_ecc_enabled is not None:
        if not isinstance(cache_ecc_enabled, bool):
            raise ConfigValidationError(
                f"cache_ecc_enabled must be a boolean, "
                f"got {cache_ecc_enabled!r}"
            )
    cache_ecc_scope = config.get("cache_ecc_scope")
    if cache_ecc_scope is not None and cache_ecc_scope != "data":
        raise ConfigValidationError(
            f"cache_ecc_scope must be data, got {cache_ecc_scope!r}: the cache "
            f"ECC covers the data array only. For faults in the tag array use "
            f"fault: cache_tag_parity"
        )

    # Per-level cache ECC policy. The C906 TRM and Cortex-
    # A53 TRM both ship per-array policy (L1 = parity-only, L2 =
    # SECDED). Default (None) = inherit cache_ecc_enabled global.
    valid_policies = {"parity", "secded", "none"}
    for policy_key in ("cache_ecc_policy_l1d", "cache_ecc_policy_l1i",
                        "cache_ecc_policy_l2"):
        policy_val = config.get(policy_key)
        if policy_val is not None:
            if policy_val not in valid_policies:
                raise ConfigValidationError(
                    f"{policy_key} must be one of "
                    f"{sorted(valid_policies)}, got {policy_val!r}"
                )
            # Reject inconsistent combination: ECC globally off + per-
            # level policy demanding ECC. Silent confusion otherwise.
            if (cache_ecc_enabled is False and policy_val != "none"):
                raise ConfigValidationError(
                    f"{policy_key}={policy_val!r} requires "
                    f"cache_ecc_enabled=true. Per-level policy is "
                    f"meaningless without the ECC oracle engaged."
                )

    # Cache ECC modelling is single-core only. The snoop / coherent-response paths in
    # hfim-sim-gem5/gem5/src/mem/cache/cache.cc (lines 1009 / 1216 / 1222)
    # ship blk->data raw to upper caches without going through
    # applyFimEccDecode. For a single-core C906 with no L2 sharers
    # that path never fires; for any multi-core configuration the
    # decode is bypassed and ECC-on campaigns produce silent SDCs
    # that the model claims to mask. Reject the dangerous combination
    # outright.
    num_cores = config.get("num_cores")
    if num_cores is not None and cache_ecc_enabled:
        if not isinstance(num_cores, int) or num_cores < 1:
            raise ConfigValidationError(
                f"num_cores must be a positive integer when "
                f"cache_ecc_enabled is set, got {num_cores!r}"
            )
        if num_cores > 1:
            raise ConfigValidationError(
                f"cache_ecc_enabled=true is single-core only "
                f"(num_cores={num_cores}). The snoop / coherent-response "
                f"paths do not apply the ECC decode, so multi-core ECC "
                f"campaigns produce silent SDCs that the model "
                f"claims to mask. Either set num_cores=1 or disable "
                f"cache_ecc_enabled."
            )

    # Multicore injection knobs. num_cores + target_core are
    # backend-agnostic campaign params. The rules differ by backend
    # because the backends' multicore control models differ:
    #   - qemu: per-hart register/memory injection is feasible via
    #     -smp N + GDB thread-select, but icount is a GLOBAL budget
    #     under SMP round-robin (not a per-hart coordinate) and
    #     bit-exact replay is single-vCPU only. So multicore QEMU must
    #     use breakpoint timing; icount+multicore is rejected here.
    #   - gem5 (classic): multicore is blocked entirely - the
    #     cache-ECC snoop/coherent-response decode is unwired.
    #     The ECC gate above already rejects
    #     cache_ecc_enabled+multicore; a plain classic multicore run
    #     has no coherence model, so cross-core injection is
    #     meaningless. Steer users to gem5-ruby.
    #   - gem5-ruby: multicore coherence injection is the intended
    #     path, validated there, not here.
    # This block validates shape + the qemu icount rule. The
    # non-reproducibility WARNING for qemu num_cores>1 is emitted at
    # the campaign layer (base_campaign.setup), where the logger lives.
    num_cores = config.get("num_cores")
    if num_cores is not None:
        if not isinstance(num_cores, int) or num_cores < 1:
            raise ConfigValidationError(
                f"num_cores must be a positive integer, got "
                f"{num_cores!r}"
            )

    # target_core: a hart (2), a list of harts ([0, 2]) the injections are
    # drawn from, or "random" (every hart of target_cluster, the default
    # with num_cores > 1). Harts are numbered within their cluster.
    target_core = config.get("target_core")
    _check_shared_stack(config, num_cores)
    if target_core == ARRIVING:
        _check_arriving(config, num_cores)
    if target_core is not None:
        if isinstance(target_core, str):
            if target_core not in ("random", ARRIVING):
                raise ConfigValidationError(
                    f"target_core must be a hart number, a list of them, "
                    f"'random' or 'arriving', got {target_core!r}")
            harts = []
        elif isinstance(target_core, list):
            if not target_core:
                raise ConfigValidationError("target_core is an empty list")
            harts = target_core
        else:
            harts = [target_core]
        for hart in harts:
            if isinstance(hart, bool) or not isinstance(hart, int) or hart < 0:
                raise ConfigValidationError(
                    f"target_core must be a non-negative integer, a list of "
                    f"them or 'random', got {target_core!r}")
        if len(set(harts)) != len(harts):
            raise ConfigValidationError(
                f"target_core lists a hart twice: {target_core!r}")
        # Harts index into [0, num_cores). num_cores defaults to 1 when
        # unset, so a hart > 0 without num_cores is an error too.
        effective_cores = num_cores if num_cores is not None else 1
        for hart in harts:
            if hart >= effective_cores:
                raise ConfigValidationError(
                    f"target_core={hart} is out of range for "
                    f"num_cores={effective_cores}; valid range is "
                    f"[0, {effective_cores}).")

    # target_cluster selects a cpu-cluster on a heterogeneous SoC
    # (e.g. PolarFire: E51 e-cluster=0, U54 u-cluster=1). Each cluster is a
    # separate GDB inferior; select_hart binds it. 0 (the default) is the
    # single-cluster path. Only meaningful with num_cores>1.
    # memory_per_core splits a memory target into one slice per hart; it
    # needs several harts and a memory fault to make sense.
    if config.get("memory_per_core"):
        if (num_cores or 1) <= 1:
            raise ConfigValidationError(
                "memory_per_core needs num_cores > 1: it splits the memory "
                "target into one slice per hart")
        kinds = config.get("target_types") or [config.get("fault")]
        if "memory" not in [str(k) for k in kinds if k]:
            raise ConfigValidationError(
                "memory_per_core applies to memory faults; this campaign "
                "injects no memory fault")

    target_cluster = config.get("target_cluster")
    if target_cluster is not None:
        if not isinstance(target_cluster, int) or target_cluster < 0:
            raise ConfigValidationError(
                f"target_cluster must be a non-negative integer, got "
                f"{target_cluster!r}"
            )
        if target_cluster > 0:
            effective_cores = num_cores if num_cores is not None else 1
            if effective_cores <= 1:
                raise ConfigValidationError(
                    f"target_cluster={target_cluster} needs num_cores>1 "
                    f"(a multi-cluster SoC); got num_cores={effective_cores}."
                )
            # The board says how many clusters it has (board.yaml
            # cpu.clusters); QEMU virt and any board that declares none
            # has one.
            from fim.utils.board import clusters
            declared = clusters(config)
            if target_cluster >= declared:
                raise ConfigValidationError(
                    f"target_cluster={target_cluster} but the board has "
                    f"{declared} cluster{'s' if declared != 1 else ''} "
                    f"(board.yaml cpu.clusters); use a board that declares "
                    f"more clusters (e.g. microchip-icicle-kit, clusters: 2) "
                    f"or a lower target_cluster."
                )

    if num_cores is not None and num_cores > 1:
        backend = config.get("simulator_backend", "qemu")
        if backend == "qemu":
            # Multicore QEMU cannot use icount as a per-hart timing
            # coordinate (see block comment). Force the user onto
            # breakpoint mode explicitly rather than silently
            # mistiming injections.
            injection_mode = config.get("injection_mode", INJECTION_MODE_DEFAULT)
            if injection_mode == "icount":
                raise ConfigValidationError(
                    "injection_mode=icount is incompatible with "
                    "num_cores>1 on the QEMU backend. Under SMP, QEMU "
                    "runs single-threaded round-robin TCG and icount "
                    "is a GLOBAL instruction budget, not a per-hart "
                    "retirement count - so an icount value cannot "
                    "target a specific hart's timeline. Use "
                    "injection_mode=breakpoint for multicore QEMU "
                    "campaigns. (Bit-exact seed replay is also "
                    "unavailable under QEMU SMP; the campaign will "
                    "warn.)"
                )
        elif backend == "gem5":
            raise ConfigValidationError(
                f"num_cores={num_cores} (>1) is not supported on the "
                f"classic gem5 backend: it has no correct multicore "
                f"coherence path (the cache snoop/coherent-response "
                f"ECC decode is unwired). For "
                f"multicore coherence injection use "
                f"simulator_backend: gem5-ruby."
            )

    # Opt-in random-DRAM fallback for memory targets.
    # When true, the framework lets the C++ side pick a random DRAM
    # address per injection instead of using the Python-resolved
    # memory_start/end window. Closer to silicon SEU physics; user
    # explicitly opts in because it makes per-row reasoning impossible.
    memory_random_fallback = config.get("memory_random_fallback")
    if memory_random_fallback is not None:
        if not isinstance(memory_random_fallback, bool):
            raise ConfigValidationError(
                f"memory_random_fallback must be a boolean, "
                f"got {memory_random_fallback!r}"
            )

    sampling_with_replacement = config.get("sampling_with_replacement", True)
    if not isinstance(sampling_with_replacement, bool):
        raise ConfigValidationError(
            "sampling_with_replacement must be a boolean, "
            f"got {sampling_with_replacement!r}"
        )
    if not sampling_with_replacement:
        if memory_random_fallback:
            raise ConfigValidationError(
                "sampling_with_replacement=false cannot be combined with "
                "memory_random_fallback=true because the simulator chooses a "
                "new address after faultlist generation."
            )
        live_stack = (
            config.get("section") == ".stack-live"
            or config.get("memory_start") == ".stack-live"
        )
        if (live_stack and "memory" in (config.get("target_types") or [])
                and config.get("injection_mode", INJECTION_MODE_DEFAULT) == "breakpoint"):
            raise ConfigValidationError(
                "sampling_with_replacement=false cannot be combined with "
                "section: .stack-live and injection_mode: breakpoint because "
                "the live stack address is retargeted after faultlist generation."
            )

    # Statistical fault injection: the `sampling:` block and every setting
    # it is combined with (refused, warned or supported; see sampling_view).
    from fim.campaigns.sampling_view import check_sampling
    check_sampling(config)

    # Validate bit_width
    bit_width = derived_bit_width(config)
    if bit_width not in VALID_BIT_WIDTHS:
        raise ConfigValidationError(
            f"bit_width must be one of {sorted(VALID_BIT_WIDTHS)}"
        )

    # Optional effective-XLEN declaration. When present it
    # must be a real RISC-V width; the register injection path caps the
    # fault-model draw at this width (register_campaign) and the GDB
    # controller treats every width decision accordingly.
    xlen = config.get("xlen")
    if xlen is not None:
        if not isinstance(xlen, int) or isinstance(xlen, bool) \
                or xlen not in (32, 64):
            raise ConfigValidationError(
                f"xlen must be 32 or 64, got {xlen!r}"
            )

    # Validate timeout. Either a positive number (explicit wall-clock cap) or
    # the string "auto", which defers to a golden-derived value (1.5x the golden
    # run's execution time by default) resolved in base_campaign.setup() once the
    # golden trace.json is loaded. "auto" keeps the cap tied to the actual
    # workload instead of a hardcoded literal that has no provenance.
    timeout = config.get("timeout")
    if isinstance(timeout, str):
        if timeout.strip().lower() != "auto":
            raise ConfigValidationError(
                "timeout must be a positive number or the string \"auto\""
            )
    elif not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ConfigValidationError(
            "timeout must be a positive number or the string \"auto\""
        )

    # Validate timeout_factor (only consulted when timeout == "auto")
    timeout_factor = config.get("timeout_factor", 1.5)
    if not isinstance(timeout_factor, (int, float)) or timeout_factor <= 0:
        raise ConfigValidationError("timeout_factor must be a positive number")

    # Validate timeout_floor (only consulted when timeout == "auto")
    timeout_floor = config.get("timeout_floor")
    if timeout_floor is not None:
        if not isinstance(timeout_floor, (int, float)) or timeout_floor <= 0:
            raise ConfigValidationError("timeout_floor must be a positive number")

    # Validate precise_stop_margin (only consulted in icount mode)
    margin = config.get("precise_stop_margin")
    if margin is not None:
        if isinstance(margin, bool) or not isinstance(margin, int) or margin < 0:
            raise ConfigValidationError(
                "precise_stop_margin must be a non-negative integer number of "
                "instructions (0 disables it)")
        if config.get("injection_mode", INJECTION_MODE_DEFAULT) != "icount":
            warnings.warn(
                "precise_stop_margin only applies to injection_mode: icount, "
                "where a stop is placed by instruction count. The other modes "
                "name an address or a moment and do not use it.",
                stacklevel=2,
            )

    # Validate injection_mode
    injection_mode = config.get("injection_mode", INJECTION_MODE_DEFAULT)
    if injection_mode not in VALID_INJECTION_MODES:
        raise ConfigValidationError(
            f"Invalid injection_mode '{injection_mode}'. "
            f"Valid values: {', '.join(sorted(VALID_INJECTION_MODES))}"
        )

    # Validate timer_scale_factor (only used in timer mode)
    timer_scale_factor = config.get("timer_scale_factor", 0.00001)
    if not isinstance(timer_scale_factor, (int, float)) or timer_scale_factor <= 0:
        raise ConfigValidationError("timer_scale_factor must be a positive number")

    # Validate min_instructions
    min_instructions = config.get("min_instructions", 0)
    if not isinstance(min_instructions, int) or min_instructions < 0:
        raise ConfigValidationError("min_instructions must be a non-negative integer")

    # Validate max_instructions
    max_instructions = config.get("max_instructions")
    if max_instructions is not None:
        if not isinstance(max_instructions, int) or max_instructions <= 0:
            raise ConfigValidationError("max_instructions must be a positive integer or null")
        if max_instructions <= min_instructions:
            raise ConfigValidationError(
                f"max_instructions ({max_instructions}) must be greater than "
                f"min_instructions ({min_instructions})"
            )

    # Validate hang_icount_factor. Backend-agnostic semantic: "post-injection,
    # cut the run once it executes more than factor x the golden instruction
    # count and call it a hang." This mirrors SOFIA's FIM_HANG_THRESHOLD=0.5
    # (1.5x golden_icount). It is distinct from `timeout` (wall-clock seconds):
    # hang_icount_factor cuts by INSTRUCTIONS so the cutoff is deterministic and
    # comparable across simulators, where wall-clock is not.
    #
    # Resolution is per-backend (validation is identical):
    #   - QEMU  : armed as a second icount-plugin target at factor x golden_icount;
    #             requires injection_mode == "icount" (the plugin is only loaded
    #             there). A hit is classified TIMEOUT (the SOFIA-Hang equivalent).
    #   - others: the controller class says (enforces_instruction_budget).
    #             OVP stops every replay there, and so does gem5 on a
    #             full-system platform (gem5_platform). gem5 SE and Ruby
    #             and hardware have none, so they are refused here, before
    #             a golden or a station lock, and again at campaign setup.
    # Unset => no icount cutoff; the run is bounded only by `timeout` seconds,
    # i.e. behaviour is byte-identical to today (rollback path).
    hang_icount_factor = config.get("hang_icount_factor")
    if hang_icount_factor is not None:
        if not isinstance(hang_icount_factor, (int, float)) or hang_icount_factor <= 0:
            raise ConfigValidationError(
                "hang_icount_factor must be a positive number or null"
            )
        backend = config.get("simulator_backend", "qemu")
        if backend == "qemu" and injection_mode != "icount":
            raise ConfigValidationError(
                "hang_icount_factor on the QEMU backend requires "
                "injection_mode: icount (the icount plugin is only loaded in "
                "icount mode). Set injection_mode: icount or remove "
                "hang_icount_factor."
            )
        refuse_unenforced_budget(hang_icount_factor, backend, config)

    # Validate log_level
    log_level = config.get("log_level", "INFO")
    if log_level not in VALID_LOG_LEVELS:
        raise ConfigValidationError(
            f"Invalid log_level '{log_level}'. "
            f"Valid values: {', '.join(sorted(VALID_LOG_LEVELS))}"
        )

    # Validate ports
    gdb_port = config.get("gdb_port", 1234)
    if not isinstance(gdb_port, int) or not (1 <= gdb_port <= 65535):
        raise ConfigValidationError("gdb_port must be an integer between 1 and 65535")

    qmp_port = config.get("qmp_port", 4444)
    if not isinstance(qmp_port, int) or not (1 <= qmp_port <= 65535):
        raise ConfigValidationError("qmp_port must be an integer between 1 and 65535")

    if gdb_port == qmp_port:
        raise ConfigValidationError("gdb_port and qmp_port must be different")

    # Validate completion_patterns (optional)
    completion_patterns = config.get("completion_patterns")
    if completion_patterns is not None:
        if not isinstance(completion_patterns, list):
            raise ConfigValidationError("completion_patterns must be a list")
        if len(completion_patterns) == 0:
            raise ConfigValidationError("completion_patterns must not be empty")
        for i, pattern in enumerate(completion_patterns):
            if not isinstance(pattern, str) or not pattern.strip():
                raise ConfigValidationError(
                    f"completion_patterns[{i}] must be a non-empty string"
                )

    # Validate results configuration (optional)
    results = config.get("results")
    if results is not None:
        validate_results_config(results)
