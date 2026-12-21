# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Configuration Resolver.

One resolution reads every Source once (sources.SourceSnapshot), then:
canonicalises keys, checks each Source against what it may state, fills
what the campaign leaves unset from the files it includes (includes.py),
checks Applicability and Operator Override conflicts, derives
and defaults, validates, and seals the result as a read-only ResolvedConfig
that carries an Origin for every value.

`fim.utils.config.load_config` is a wrapper of `resolve()`; its checks and
merge are the steps below, in order (the resolved values are pinned by
tests/configuration/test_resolution_golden.py).
"""

from __future__ import annotations

import json
import os
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from . import schema as _schema
from .frozen import FrozenConfig, freeze, thaw
from .sources import (SourceFile, SourceSnapshot, 
                      read_template, read_yaml, repository_root)


def _package_backends(ref: str) -> Optional[List[str]]:
    """The backends a simulator reference's installed manifest declares, or
    None when it is not installed here (nothing to compare then)."""
    from fim.core.simulator_manifest import (SimulatorManifestError, find_manifest,
                                             load_manifest, parse_package_ref)
    try:
        name, version = parse_package_ref(ref)
        return [str(b) for b in load_manifest(find_manifest(name, version)).get("backends") or []]
    except (SimulatorManifestError, OSError, ValueError):
        return None


def _follow_template_probe(config: Dict[str, Any], origins: Dict[str, "Origin"],
                           template: SourceFile) -> None:
    """The template's probe pin is a hardware campaign's, unless the
    campaign states one: the probe package that serves the
    template's board, installed by `hfim setup` like its simulator. A
    campaign on another backend has no probe to follow."""
    pinned = template.data.get("probe")
    if config.get("simulator_backend") != "hardware":
        return
    if isinstance(pinned, str) and pinned.strip() and not config.get("probe"):
        config["probe"] = pinned
        origins["probe"] = Origin(_schema.Source.TEMPLATE_MANIFEST.value, template.path)


def _follow_template_simulator(config: Dict[str, Any], origins: Dict[str, "Origin"],
                               template: SourceFile, L) -> None:
    """The template's simulator pin is the campaign's, unless the campaign
    states one. A campaign may not leave its template's
    backend: the template's boot layer is built for that backend. Another
    package or version of the same backend runs as stated, with a warning
    that names both pins, and the choice is kept for the Provenance."""
    pinned = template.data.get("simulator")
    if not isinstance(pinned, str) or not pinned.strip():
        return
    own = config.get("simulator")
    if not own:
        config["simulator"] = pinned
        origins["simulator"] = Origin(_schema.Source.TEMPLATE_MANIFEST.value, template.path)
        return
    config["_template_simulator"] = pinned
    from fim.core.simulator_manifest import canonical_ref
    if canonical_ref(str(own)) == canonical_ref(pinned):
        return
    theirs, mine = _package_backends(pinned), _package_backends(str(own))
    if theirs and mine and not set(theirs) & set(mine):
        raise L.ConfigValidationError(
            f"this campaign pins simulator {own} ({', '.join(mine)}), but its template "
            f"({template.path}) is built for {pinned} ({', '.join(theirs)}): its boot "
            f"layer runs on {', '.join(theirs)} only. Delete simulator: to follow the "
            f"template, or use a template made for {', '.join(mine)}.")
    warnings.warn(
        f"this campaign pins simulator {own}; its template ({template.path}) pins "
        f"{pinned}. It runs on {own}, as stated. Delete simulator: from the campaign "
        f"to follow the template.", stacklevel=2)


# The board properties each gem5 Setting is derived from.
_GEM5_BOARD_PROPERTIES = {"cpu_model": ("cpu.model",), "cpu_clock": ("cpu.clock",),
                          "memory_size": ("memory.size",), "cache_config": ("cache",)}


def _derive_gem5_machine(config: Dict[str, Any], origins: Dict[str, "Origin"], L) -> None:
    """The machine the board is, for gem5: its CPU model, clock, memory
    size and cache hierarchy become the campaign's unless the campaign
    states them, as the board's QEMU machine does for QEMU. A cache_config
    the campaign states takes the fields it leaves out from the board's
    cache. The board's emulation: section is QEMU's and gives a gem5 run nothing, its hart count included. A board's
    AtomicSimpleCPU gives way to TimingSimpleCPU for a target in a cache or
    in Ruby, as the default does (the loader's Derivation)."""
    from fim.core.gem5_launch import DEFAULT_CPU_MODEL, caches_over
    from fim.utils.board import gem5_shape
    board = str(config["board_spec"])
    target = (config.get("fault_target") or config.get("fault")
              or (config.get("target_types") or [""])[0])
    for key, value in gem5_shape(config).items():
        props = _GEM5_BOARD_PROPERTIES[key]
        stated = config.get(key)
        if key == "cache_config" and isinstance(stated, Mapping) and stated:
            merged = caches_over(stated, value)
            if merged != dict(stated):
                config[key] = merged
                origins[key] = Origin("derived", board, derived_from=(key,) + props)
            continue
        if stated not in (None, "", {}):
            continue
        if key == "cpu_model" and value == DEFAULT_CPU_MODEL and L._gem5_needs_timing_cpu(
                {"simulator_backend": config.get("simulator_backend"), "fault_target": target}):
            continue
        config[key] = value
        origins[key] = Origin("derived", board, derived_from=props)


def origin_of(config: Any, key: str) -> Optional["Origin"]:
    """Where a resolved value came from, or None (a plain dict has none)."""
    return (getattr(config, "origins", None) or {}).get(key)


@dataclass(frozen=True)
class Origin:
    """Where one Resolved Value came from."""
    source: str                       # a Source kind, "default" or "derived"
    where: str = ""                   # the file, variable or option
    spelling: str = ""                # the key as written, when an alias
    derived_from: Tuple[str, ...] = ()
    # For an included file, the files from the one run down to the one that
    # includes `where` (--explain names the chain).
    via: Tuple[str, ...] = ()

    def text(self) -> str:
        out = self.source
        if self.where:
            out += f" {self.where}"
        if self.via:
            out += f" (included by {' -> '.join(self.via)})"
        if self.spelling:
            out += f" (written {self.spelling})"
        if self.derived_from:
            out += f" (from {', '.join(self.derived_from)})"
        return out


class ResolvedConfig(FrozenConfig):
    """The read-only configuration, with the Origin of each value, the
    repository root its paths are under, and the Configuration Digest of
    the values (Origins excluded)."""
    __slots__ = ("origins", "digest", "root", "template")


def _portable(value: Any, root: str) -> Any:
    if isinstance(value, dict):
        return {k: _portable(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [_portable(v, root) for v in value]
    if isinstance(value, str) and root and (value == root or value.startswith(root + os.sep)):
        return "<repo>" + value[len(root):]
    return value


def digest_of(values: Mapping[str, Any], root: str = "") -> str:
    """sha256 of the canonical JSON of the values, Run Fact keys (`_`) left
    out and paths under the repository root written relative to it, so the
    same Sources give the same digest wherever the repository lives
    Two resolutions with this digest hold the same values."""
    from fim.core.artifacts.records import sha256_bytes
    public = {k: _portable(thaw(v), root) for k, v in values.items()
              if not str(k).startswith("_")}
    blob = json.dumps(thaw(public), sort_keys=True, default=str, separators=(",", ":"))
    return sha256_bytes(blob.encode())


# Derived keys and what they come from (for their Origin).
_DERIVED_FROM = {
    "fault_target": ("fault", "target_types"),
    "target_types": ("fault_target",),
    "memory_start": ("section",),
    "memory_end": ("section",),
    "injection_mode": ("simulator_backend",),
    "cache_level_sweep": ("target_types",),
    "serial_feeder_cmd": ("coprocess",),
    "_coprocess_campaign": ("coprocess",),
    "board_spec": ("template manifest board",),
    "timeout": ("injection_timeout",),
    "cpu_model": ("simulator_backend", "fault_target"),
}


def collect(config_path: str, options: Optional[Mapping[str, Any]] = None,
            environment: Optional[Mapping[str, str]] = None) -> SourceSnapshot:
    """Read the campaign file; the files it includes and the template are
    read in resolve() once the campaign's own keys are known."""
    from fim.utils.config import ConfigError, ConfigFileNotFoundError
    if not os.path.exists(config_path):
        raise ConfigFileNotFoundError(f"Configuration file not found: {config_path}")
    try:
        data = read_yaml(config_path)
    except Exception as e:  # yaml.YAMLError and OSError, as the loader said
        import yaml
        if isinstance(e, yaml.YAMLError):
            raise ConfigError(f"Failed to parse YAML: {e}")
        raise ConfigError(f"Failed to read config file: {e}")
    if data is None:
        raise ConfigError("Configuration file is empty")
    if not isinstance(data, dict):
        raise ConfigError("Configuration must be a YAML dictionary")
    return SourceSnapshot(campaign=SourceFile(config_path, data),
                          environment=dict(os.environ if environment is None else environment),
                          options=dict(options or {}))


def _canonical_file(L):
    """The canonical keys of one included file, checked as a campaign's are:
    Retired Keys warn and drop, aliases map, an unknown key is refused."""
    def canonical(data: Dict[str, Any], where: str) -> Dict[str, Any]:
        out = L._apply_key_aliases(data)
        L._check_key_spelling(out, f" in {where}")
        return out
    return canonical


def resolve(config_path: str, options: Optional[Mapping[str, Any]] = None,
            environment: Optional[Mapping[str, str]] = None) -> ResolvedConfig:
    """Resolve one campaign file. Raises ConfigError (and its subclasses)
    on a refusal; warnings are emitted as UserWarning."""
    from fim.utils import config as L   # the checks and rules of the loader
    from . import includes as I

    snap = collect(config_path, options, environment)
    origins: Dict[str, Origin] = {}
    campaign_src = snap.campaign.path
    root = repository_root(config_path).resolve()

    # -- Canonicalise (Retired Keys warn and drop; aliases map) ------------
    raw = snap.campaign.data
    batch = L.is_batch_config(raw)
    named = [] if batch else I.include_list(raw, campaign_src)
    config = L._apply_key_aliases({k: v for k, v in raw.items()
                                   if batch or k != _schema.INCLUDE_KEY})
    for key in config:
        spelled = next((a for a, c in L.KEY_ALIASES.items() if c == key and a in raw), "")
        if key == "timeout" and "injection_timeout" in raw:
            spelled = "injection_timeout"
        origins[key] = Origin(_schema.Source.CAMPAIGN.value, campaign_src, spelled)

    # -- Check the campaign file's keys ---------------------------------------
    if not batch:
        L._check_key_spelling(config, f" in {config_path}")

    # -- Command Options win over the files ----------------------------------
    for key, value in snap.options.items():
        s = _schema.BY_KEY.get(key)
        if s is None or _schema.Source.COMMAND_OPTION not in s.sources:
            raise L.ConfigValidationError(f"{key} cannot be given as a command option")
        if value is not None:
            config[key] = value
            origins[key] = Origin(_schema.Source.COMMAND_OPTION.value, s.command_option)

    # -- Included Files fill what the file run left unset ---------------------
    chain = I.apply(Path(config_path), named, config, root, _canonical_file(L))
    snap.included = chain.files
    for key, filled in chain.filled.items():
        origins[key] = Origin(_schema.Source.INCLUDED_FILE.value, filled.path, via=filled.chain)

    # -- Template Manifest: read once, here ------------------------------------
    snap.template = read_template(config_path)
    if not batch:
        read = I.record(chain.files, chain.filled, root)
        if read:
            # A Run Fact: every file of the chain with the hash of what was
            # read, for the Provenance (outside the Configuration Digest).
            config["_included_files"] = read
            origins["_included_files"] = Origin("derived")
        included = {k: o.where for k, o in origins.items()
                    if o.source == _schema.Source.INCLUDED_FILE.value}
        L.refuse_flop_off_rtl(config)
        L._check_backend(config, included)
        L._check_operator_overrides(config, included)

    # -- Board Description -----------------------------------------------------
    if not config.get("board_spec") and snap.template is not None:
        board = snap.template.data.get("board")
        if isinstance(board, str) and board:
            path = (Path(snap.template.path).parent / board).resolve()
            if path.is_file():
                config["board_spec"] = str(path)
                origins["board_spec"] = Origin("derived", snap.template.path,
                                               derived_from=_DERIVED_FROM["board_spec"])
    if snap.template is not None:
        L.check_template_data(snap.template.data, snap.template.path)
        _follow_template_simulator(config, origins, snap.template, L)
        _follow_template_probe(config, origins, snap.template)
    if config.get("board_spec"):
        # A campaign's own board_spec is a path under the repository like
        # every path Setting, rooted here, before the board is
        # read: read against the working directory, a run started elsewhere
        # found no file and took nothing from the board, silently.
        from .sources import absolute_under
        config["board_spec"] = absolute_under(root, config["board_spec"])
        if not Path(config["board_spec"]).is_file():
            warnings.warn(f"board_spec {config['board_spec']}: no such file; nothing "
                          f"comes from a board", stacklevel=3)
    if config.get("board_spec"):
        from fim.utils.board import check_board_file, machine_shape
        check_board_file(str(config["board_spec"]))
        if str(config.get("simulator_backend") or "qemu").startswith("gem5"):
            _derive_gem5_machine(config, origins, L)
        else:
            # The machine the board is: its QEMU machine, CPU
            # and memory and its hart count become the campaign's unless the
            # campaign states them, here, once, so every reader of the
            # configuration (validation, the Views, the Records) sees the same.
            for key, value in machine_shape(config).items():
                if config.get(key) in (None, ""):
                    config[key] = value
                    origins[key] = Origin("derived", str(config["board_spec"]),
                                          derived_from=("cpu.harts",) if key == "num_cores"
                                          else (f"emulation.{key}",))

    # -- Derive and default ---------------------------------------------------
    before = dict(config)
    config = L.apply_defaults(config)
    for key, value in config.items():
        if key in before and before[key] is not None:
            continue
        if key in _DERIVED_FROM and not (key in L.DEFAULTS and value == L.DEFAULTS[key]):
            origins[key] = Origin("derived", derived_from=_DERIVED_FROM[key])
        else:
            origins[key] = Origin("default")

    # -- Validate and the Cross-Setting Rules --------------------------------
    L.validate_config(config)
    from fim.core.configuration.lifecycle_rules import validate_and_normalize
    from fim.core.lifecycle import LifecycleConfigError
    before = dict(config)
    try:
        validate_and_normalize(config)
    except LifecycleConfigError as e:
        raise L.ConfigValidationError(str(e)) from e
    for key in config:
        if key not in before or config[key] != before[key]:
            origins[key] = Origin("derived", derived_from=_DERIVED_FROM.get(key, ("coprocess",)))

    # -- Inapplicable Settings that warn ---------------------------------------
    # include_int / include_floats tune the auto register pool only; with an
    # explicit register list they act on nothing, so the Resolver warns and
    # drops them.
    if (isinstance(config.get("target_registers"), list) and not config.get("auto_registers")
            and any(k in config for k in ("include_int", "include_floats"))):
        warnings.warn("include_int/include_floats only apply to auto register selection; "
                      "ignored with an explicit target_registers list (no auto_registers)",
                      stacklevel=3)
        for k in ("include_int", "include_floats"):
            config.pop(k, None)
            origins.pop(k, None)

    # -- Paths: one base, the repository root -----------------------------------
    from .sources import absolute_under
    for key in _schema.ROOTED_SETTINGS:
        if key in config:
            config[key] = absolute_under(root, config[key],
                                         executable=key in _schema.EXECUTABLE_SETTINGS)

    # -- Seal ------------------------------------------------------------------
    frozen = freeze(config)
    out = ResolvedConfig(frozen)
    out.origins = {k: v for k, v in origins.items() if k in out}
    out.root = str(root)
    # The Template Manifest as this resolution read it, so no Consumer reads
    # the file again.
    out.template = (snap.template.path, dict(snap.template.data)) if snap.template else (None, {})
    out.digest = digest_of(out, out.root)
    return out


def explain(config: ResolvedConfig) -> List[str]:
    """One line per Setting: its value and where it came from."""
    lines = []
    for key in sorted(k for k in config if not str(k).startswith("_")):
        origin = config.origins.get(key)
        value = json.dumps(thaw(config[key]), default=str)
        lines.append(f"{key} = {value}    [{origin.text() if origin else 'unknown'}]")
    return lines


# ---------------------------------------------------------------------------
# One resolution per run: written once, read by every process of
# the run, and pinned so every load of the campaign in a process returns it.
# ---------------------------------------------------------------------------

RESOLVED_FORMAT = 1


class ResolvedFileError(Exception):
    """A resolved.json this core cannot use."""


def to_json(config: ResolvedConfig, campaign: str) -> Dict[str, Any]:
    from fim import __version__
    return {
        "format": RESOLVED_FORMAT,
        "schema_version": _schema.SCHEMA_VERSION,
        "core_version": __version__,
        "campaign": os.path.abspath(campaign),
        "digest": config.digest,
        "root": config.root,
        "template": list(getattr(config, "template", (None, {}))),
        "values": thaw(config),
        "origins": {k: {"source": o.source, "where": o.where, "spelling": o.spelling,
                        "derived_from": list(o.derived_from), "via": list(o.via)}
                    for k, o in config.origins.items()},
    }


def from_json(data: Mapping[str, Any]) -> ResolvedConfig:
    if data.get("format") != RESOLVED_FORMAT:
        raise ResolvedFileError(f"resolved configuration format {data.get('format')!r}; "
                                f"this core reads {RESOLVED_FORMAT}")
    if data.get("schema_version") != _schema.SCHEMA_VERSION:
        raise ResolvedFileError(
            f"resolved with Key Schema version {data.get('schema_version')!r}; this core "
            f"has {_schema.SCHEMA_VERSION}")
    out = ResolvedConfig(freeze(dict(data["values"])))
    out.origins = {k: Origin(o["source"], o.get("where", ""), o.get("spelling", ""),
                             tuple(o.get("derived_from", ())), tuple(o.get("via", ())))
                   for k, o in (data.get("origins") or {}).items()}
    out.root = data.get("root", "")
    out.template = tuple(data.get("template") or (None, {}))
    out.digest = digest_of(out, out.root)
    if out.digest != data.get("digest"):
        raise ResolvedFileError(
            f"resolved configuration digest {data.get('digest')} does not match its "
            f"values ({out.digest})")
    return out


def write_resolved(config: ResolvedConfig, campaign: str, path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(to_json(config, campaign), fh, indent=1, sort_keys=True, default=str)
    os.replace(tmp, path)
    return path


def read_resolved(path: str) -> Tuple[ResolvedConfig, str]:
    """The resolution and the campaign file it was resolved from."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError) as e:
        raise ResolvedFileError(f"cannot read {path}: {e}") from e
    return from_json(data), data.get("campaign", "")


_PINNED: Dict[str, ResolvedConfig] = {}


def pin(campaign: str, config: ResolvedConfig) -> None:
    """Every later load of `campaign` in this process returns `config`
    (one resolution per run)."""
    _PINNED[os.path.realpath(campaign)] = config


def unpin(campaign: Optional[str] = None) -> None:
    if campaign is None:
        _PINNED.clear()
    else:
        _PINNED.pop(os.path.realpath(campaign), None)


def pinned(campaign: str, options: Optional[Mapping[str, Any]] = None) -> Optional[ResolvedConfig]:
    """The pinned resolution of `campaign`, refusing Command Options that
    disagree with it (a second resolution in disguise)."""
    config = _PINNED.get(os.path.realpath(campaign))
    if config is None:
        return None
    for key, value in (options or {}).items():
        if value is not None and config.get(key) != value:
            from fim.utils.config import ConfigValidationError
            raise ConfigValidationError(
                f"{key}={value!r} differs from this run's resolved configuration "
                f"({config.get(key)!r}); one run has one configuration")
    return config
