# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The values a gem5 run is launched with, computed once.

A gem5 campaign starts gem5 from two places: the sequential loop, through
Gem5SimulatorController.setup, and the parallel prerun, where each worker
process builds its own GEM5Controller. Both must start from the resolved
configuration: a packaged simulator's binary, config scripts and image, the
Ruby config swap and the timing CPU a cache target needs (on
AtomicSimpleCPU every cache injection fails with gem5's
`fatal: !targetCache`).

`gem5_launch` is the one place those values are derived. Both paths build
their GEM5Controller from `Gem5Launch.controller_kwargs()`, so they cannot
disagree. It also builds the gem5 Consumer View (`Gem5View`).
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

# Default cache geometry (typical embedded RISC-V), for a campaign whose
# cache_config and board state none.
DEFAULT_CACHE_CONFIG = {
    "l1i_size": "32kB",
    "l1i_assoc": 2,
    "l1d_size": "32kB",
    "l1d_assoc": 2,
    "l2_size": "256kB",
    "l2_assoc": 8,
}
# What the package's config scripts use when not told: the line size, the
# CPU clock and the memory. Core passes a line size and a clock only when
# the campaign or the board states one, so a campaign that states neither
# launches gem5 as before, on any package version.
DEFAULT_LINE_SIZE = 64
DEFAULT_CPU_CLOCK = "1GHz"
DEFAULT_MEMORY_SIZE = "256MB"
PACKAGE_DEFAULT = "the simulator package's default"


def default_cache_geometry() -> Dict[str, Any]:
    return dict(DEFAULT_CACHE_CONFIG)


def cache_hierarchy(cache_config: Optional[Mapping[str, Any]], ruby: bool = False) -> Dict[str, Any]:
    """Every field of the cache hierarchy gem5 builds for a cache_config
    (the campaign's over the board's): the default fills what
    it leaves out. Ruby's protocol has an L2 of its own (MESI_Two_Level),
    so a Ruby run has one whatever the board says."""
    stated = dict(cache_config or {})
    out = {**DEFAULT_CACHE_CONFIG, "line_size": DEFAULT_LINE_SIZE, "l2_enabled": True, **stated}
    out["l2_enabled"] = bool(out["l2_enabled"]) or ruby
    return out


def cache_args(cache_config: Optional[Mapping[str, Any]], ruby: bool = False) -> list:
    """The config script's cache options of a cache_config value: both L1s,
    the L2 when there is one (hfim-sim-gem5 23.0.3 builds an L2 only when
    asked), and the line size when stated. No L2 is
    said with --no-l2, which a package older than 23.0.3 refuses instead
    of building its own 256kB L2."""
    stated = dict(cache_config or {})
    full = cache_hierarchy(stated, ruby)
    args = [f"--cacheline-size={full['line_size']}"] if "line_size" in stated else []
    levels = ("l1i", "l1d", "l2") if full["l2_enabled"] else ("l1i", "l1d")
    for key in (f"{level}_{what}" for level in levels for what in ("size", "assoc")):
        args.append(f"--{key.replace('_', '-')}={full[key]}")
    if not full["l2_enabled"]:
        args.append("--no-l2")
    return args


DEFAULT_CPU_MODEL = "AtomicSimpleCPU"
TIMING_CPU_MODEL = "TimingSimpleCPU"


@dataclass(frozen=True)
class Gem5Launch:
    """Everything GEM5Controller is constructed with, for one campaign."""

    gem5_binary: Optional[str]
    golden_config: Optional[str]
    inject_config: Optional[str]
    cpu_model: str
    # The CPU clock, when the campaign or the board states one; the
    # package's own (DEFAULT_CPU_CLOCK) otherwise.
    cpu_clock: Optional[str]
    # The cache hierarchy the campaign and the board state, the campaign's
    # fields first; None when neither states one (cache_hierarchy fills the
    # rest with the default).
    cache_config: Optional[Dict[str, Any]]
    memory_size: str
    timeout_seconds: Any
    max_ticks: Any
    mem_backend: str
    dramsim3_ini: Optional[str]
    nvmain_config: Optional[str]
    num_cpus: int
    docker_image: Optional[str]
    docker_env: Dict[str, str] = field(default_factory=dict)
    is_ruby: bool = False
    # Why cpu_model differs from what the campaign asked for, if it does.
    cpu_model_reason: Optional[str] = None
    # The arguments a campaign adds to every golden and injection command
    # (gem5_args), after the ones the launch derives.
    gem5_args: Tuple[str, ...] = ()
    # The platform the image runs on (gem5_platform): "" for SE, else a
    # full-system board whose golden counts from its own checkpoint.
    gem5_platform: str = ""
    # Whether this campaign's runs stop at the instruction budget
    # (hang_icount_factor, --max-insts): a full-system platform on a package
    # that declares it (BUDGET_SINCE or newer). The SE and Ruby scripts take
    # only --max-ticks.
    enforces_instruction_budget: bool = False
    # The package's guest_output (manifest): the option its SE scripts take
    # to write the program's stdout and stderr to these files in the outdir.
    # Empty when it declares none (explicit paths, packages before 23.5.0).
    guest_output_option: str = ""
    guest_output_files: Tuple[str, ...] = ()

    def controller_kwargs(self, **overrides: Any) -> Dict[str, Any]:
        """Keyword arguments for GEM5Controller(...)."""
        kwargs = dict(
            gem5_binary=self.gem5_binary,
            golden_config=self.golden_config,
            inject_config=self.inject_config,
            cpu_model=self.cpu_model,
            cpu_clock=self.cpu_clock,
            cache_config=self.cache_config,
            memory_size=self.memory_size,
            timeout_seconds=self.timeout_seconds,
            max_ticks=self.max_ticks,
            mem_backend=self.mem_backend,
            dramsim3_ini=self.dramsim3_ini,
            nvmain_config=self.nvmain_config,
            num_cpus=self.num_cpus,
            docker_image=self.docker_image,
            docker_env=dict(self.docker_env) if self.docker_env else None,
            extra_args=list(self.gem5_args),
            gem5_platform=self.gem5_platform,
            guest_output_option=self.guest_output_option,
            guest_output_files=list(self.guest_output_files),
        )
        kwargs.update(overrides)
        return kwargs


def caches_over(own: Optional[Mapping[str, Any]],
                board: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """A campaign's cache_config over the board's cache fields: the
    campaign's fields win, and a campaign that sizes an L2 asks
    for one, whatever the board says. None when neither states any."""
    if board is None:
        return dict(own) if own else None
    out = {**board, **dict(own or {})}
    if own and "l2_enabled" not in own and {"l2_size", "l2_assoc"} & set(own):
        out["l2_enabled"] = True
    return out


def _stated_cache(config: Mapping[str, Any], board: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The cache_config the campaign states over the board's cache, or
    None when neither states one."""
    return caches_over(config.get("cache_config"), board.get("cache_config"))


def _fault_target(config: Mapping[str, Any]) -> str:
    ft = config.get("fault_target") or (config.get("target_types") or [""])[0] or ""
    return ft if isinstance(ft, str) else ""


# The cache whose line state bits the `coherence` target inverts. gem5's
# config script connects the cache named by --fault-target, so this target
# names a cache level there, not itself.
COHERENCE_CACHE = "l1d"


def ultra_fault_target(target_type: str) -> str:
    """The --fault-target of a pool-level (ultra) target: the target's own
    name, except `coherence`, which names the cache it faults."""
    return COHERENCE_CACHE if target_type == "coherence" else target_type


def needs_cache_hierarchy(fault_target: str, is_ruby: bool) -> bool:
    """True when the target lives in a cache, so the CPU must use one.

    fim_system.py builds icache/dcache/l2cache only for a non-Atomic CPU, so
    a cache injection on AtomicSimpleCPU leaves FIMController.target_cache
    NULL and the C++ constructor fatals (`!targetCache`). Ruby protocols need
    a timing CPU for the same reason (Atomic never touches Ruby state)."""
    ft = fault_target.lower()
    cache_ecc_parity = ft.startswith("ecc_parity_") and ft != "ecc_parity_dram"
    return is_ruby or ft.startswith("cache") or ft == "coherence" or cache_ecc_parity


def gem5_launch(config: Mapping[str, Any], simulator=None,
                exists: Callable[[str], bool] = os.path.isfile) -> Gem5Launch:
    """Derive the gem5 launch values of a campaign.

    `simulator` is the ResolvedSimulator of the campaign's `simulator:`
    reference, or None for the explicit paths (`gem5_binary`,
    `inject_config`, `golden_config`). `exists` is how the Ruby config
    script swap checks that fim_inject_ruby.py is there.
    """
    backend = str(config.get("simulator_backend") or "")
    inject_config = config.get("inject_config")
    golden_config = config.get("golden_config")
    ft = _fault_target(config)
    route = "gem5-ruby" if (backend == "gem5-ruby" or ft.startswith("ruby_")) else "gem5"
    # The Simulator Machine Binding: the package, the
    # campaign's gem5_binary, FIM_GEM5_BINARY, the default; the binary the
    # Golden Record fingerprints.
    from fim.core.machine_binding import gem5_binding
    gem5_binary = gem5_binding(config, simulator, route).binary or ""

    # The platform the image runs on. Unstated, the package's SE scripts
    # (golden / inject / inject_ruby). Stated, the package's scripts for that
    # platform, golden_<platform> and inject_<platform>: a full-system board
    # (d1, the Allwinner D1 for its bare-metal images) boots the image as
    # the board does, so it has its own scripts.
    platform = config.get("gem5_platform") or ""
    if platform and platform != "se" and (simulator is None and not (inject_config and golden_config)):
        raise ValueError(
            f"gem5_platform {platform!r} needs a simulator package with "
            f"golden_{platform} and inject_{platform} scripts, or both "
            f"golden_config and inject_config")
    if simulator is not None:
        if platform and platform != "se":
            inject_config = simulator.config(f"inject_{platform}")
            golden_config = simulator.config(f"golden_{platform}")
        else:
            inject_config = simulator.config("inject_ruby" if route == "gem5-ruby" else "inject")
            golden_config = simulator.config("golden")

    # Ruby dispatch: any one of three signals is enough. Without the swap
    # the classic fim_inject.py boots a non-Ruby system and silently ignores
    # the ruby target.
    is_ruby = ruby_route(config, gem5_binary, inject_config)
    if is_ruby and not platform and inject_config and str(inject_config).endswith("fim_inject.py"):
        ruby_inject = str(inject_config)[:-len("fim_inject.py")] + "fim_inject_ruby.py"
        if exists(ruby_inject):
            inject_config = ruby_inject
        else:
            logger.warning(
                "gem5 Ruby dispatch: Ruby signal (binary=%s, backend=%s, target=%s) "
                "but %s not found; keeping the classic fim_inject.py, ruby_* targets "
                "will fatal at the FIMController validator.",
                gem5_binary, backend, ft, ruby_inject)

    # The machine: the campaign's value, else the board's,
    # else the package's default. The Resolver has written the board's
    # values into a resolved configuration already; a configuration it did
    # not resolve reads the board here, as qemu_launch does.
    from fim.utils.board import gem5_shape
    board = gem5_shape(config)

    def stated(key: str, default: Any = None) -> Any:
        value = config.get(key)
        return value if value not in (None, "", {}) else board.get(key, default)

    cache = _stated_cache(config, board)
    asked = stated("cpu_model", DEFAULT_CPU_MODEL)
    cpu_model, reason = asked, None
    if needs_cache_hierarchy(ft, is_ruby) and asked == DEFAULT_CPU_MODEL:
        cpu_model = TIMING_CPU_MODEL
        reason = (f"AtomicSimpleCPU bypasses caches; target {ft or 'ruby'} needs a "
                  f"cache hierarchy or coherence traffic")

    return Gem5Launch(
        gem5_binary=gem5_binary or None,
        golden_config=golden_config,
        inject_config=inject_config,
        cpu_model=cpu_model,
        cpu_clock=stated("cpu_clock"),
        cache_config=cache,
        memory_size=stated("memory_size", DEFAULT_MEMORY_SIZE),
        timeout_seconds=config.get("timeout", 300),
        max_ticks=config.get("max_ticks", 0),
        mem_backend=config.get("mem_backend", "gem5_builtin"),
        dramsim3_ini=config.get("dramsim3_ini"),
        nvmain_config=config.get("nvmain_config"),
        num_cpus=int(config.get("num_cores", 1) or 1),
        docker_image=(simulator.image if simulator is not None and simulator.form == "docker"
                      else None),
        docker_env=dict(simulator.env) if simulator is not None else {},
        is_ruby=is_ruby,
        cpu_model_reason=reason,
        gem5_args=_gem5_args(config),
        gem5_platform="" if platform == "se" else platform,
        enforces_instruction_budget=_enforces_instruction_budget(
            platform, simulator, ruby=is_ruby),
        **_guest_output(simulator),
    )


def _guest_output(simulator) -> Dict[str, Any]:
    """The package's guest_output: the option its SE scripts take to write
    the program's stdout and stderr to their own files, and those files in
    the outdir, in order:

        guest_output:
          option: --guest-output
          files: [guest_stdout.txt, guest_stderr.txt]

    Nothing when the package declares none (no guest_output key). Anything
    else is a ValueError naming guest_output: null, an option that is not
    a long option name (--guest-output, not --), files that are not a
    non-empty list of distinct plain file names (not ".", "..", a path, or
    a name with a NUL byte)."""
    raw = getattr(simulator, "raw", None) or {}
    if "guest_output" not in raw:
        return {}
    declared = raw["guest_output"]
    name = getattr(simulator, "name", "simulator")
    option = declared.get("option") if isinstance(declared, dict) else None
    files = declared.get("files") if isinstance(declared, dict) else None
    if (not isinstance(option, str) or not re.fullmatch(r"--[A-Za-z0-9][-A-Za-z0-9_]*", option)
            or not isinstance(files, list) or not files
            or len(set(map(repr, files))) != len(files)
            or not all(isinstance(f, str) and f not in ("", ".", "..")
                       and "/" not in f and "\\" not in f and "\0" not in f
                       for f in files)):
        raise ValueError(
            f"{name} manifest: guest_output must be a mapping with option (a "
            f"command-line option, such as --guest-output) and files (a list of "
            f"file names), got {declared!r}")
    return {"guest_output_option": option, "guest_output_files": tuple(files)}


# The options that say which fault a gem5 run injects. HFIM sets them from
# the fault itself (GEM5Controller.run_injection); one more in gem5_args
# would come later on the command line and win, so the run would inject a
# fault other than the one injections.csv records.
FAULT_OPTIONS = (
    "--fault-type", "--fault-target", "--fault-mask", "--fault-model",
    "--fault-size", "--inject-at-instr", "--warmup-instr", "--injection-report",
    "--cache-set", "--cache-way", "--cache-byte", "--cache-valid-pick",
    "--dram-seed", "--ruby-target-addr", "--fault-persistence",
)


# The first hfim-sim-gem5 whose full-system scripts take --max-insts and
# report a run stopped there as max_insts.
BUDGET_SINCE = "23.5.0"


def platform_takes_instruction_budget(config: Mapping[str, Any]) -> bool:
    """Whether the campaign runs on a full-system platform, whose scripts
    take --max-insts (gem5 SE and Ruby take no instruction budget), as far
    as the configuration says before the package is resolved: a Ruby run
    (ruby_route, the launch's own decision) does not, nor does a reference
    that pins hfim-sim-gem5 below BUDGET_SINCE. An unpinned package is
    checked at setup (Gem5Launch.enforces_instruction_budget)."""
    config = config or {}
    platform = str(config.get("gem5_platform") or "").strip().lower()
    if not platform or platform == "se":
        return False
    if ruby_route(config, config.get("gem5_binary")):
        return False
    ref = str(config.get("simulator") or "").strip()
    if not ref:
        return True
    from fim.core.simulator_manifest import core_in_range, parse_package_ref
    try:
        # The resolver's own reading of the pin: gem5@, HFIM-SIM-GEM5@ and
        # hfim-sim-gem5@ name one package.
        name, version = parse_package_ref(ref)
    except Exception:
        return True  # not a reference this reads: the setup check reads the package
    if name != "hfim-sim-gem5" or not version:
        return True
    try:
        return core_in_range(f">={BUDGET_SINCE}", version)
    except Exception:
        return True  # not a plain version: the setup check reads the package


def _enforces_instruction_budget(platform: str, simulator, ruby: bool = False) -> bool:
    """True on a full-system platform whose package is BUDGET_SINCE or
    newer, unless the launch routes the run to Ruby: fim_inject_ruby.py
    stops only at --max-ticks and ignores --max-insts. An explicit gem5
    path names no version and is taken at its word, as cache_lines: valid
    is."""
    if not platform or platform == "se" or ruby:
        return False
    if simulator is None or getattr(simulator, "name", "") != "hfim-sim-gem5":
        return True
    from fim.core.simulator_manifest import core_in_range
    return core_in_range(f">={BUDGET_SINCE}", simulator.version)


def _gem5_args(config: Mapping[str, Any]) -> Tuple[str, ...]:
    """The campaign's gem5_args: a list of strings, each one argument, none
    of them an option that defines the fault (FAULT_OPTIONS)."""
    value = config.get("gem5_args") or []
    if isinstance(value, str) or not all(isinstance(a, str) for a in value):
        raise ValueError("gem5_args must be a list of strings, one argument each")
    for arg in value:
        name = arg.split("=", 1)[0]
        # argparse takes any unambiguous prefix of an option, so a prefix
        # names the option too.
        taken = [o for o in FAULT_OPTIONS
                 if name.startswith("--") and len(name) > 2 and o.startswith(name)]
        if taken:
            raise ValueError(
                f"gem5_args {arg!r} sets {taken[0]}, which HFIM sets from each "
                "fault of the faultlist; state the fault in the campaign "
                "(faultlist, memory_access_size, fault_model, ...) instead")
    return tuple(value)


# The package's Ruby injection script: it builds the Ruby memory system and
# stops only at --max-ticks (it takes no --max-insts).
RUBY_INJECT_SCRIPT = "fim_inject_ruby.py"


def is_ruby_script(path: Any) -> bool:
    """Whether a config script is the package's Ruby injection script."""
    return os.path.basename(str(path or "")) == RUBY_INJECT_SCRIPT


def ruby_route(config: Mapping[str, Any], gem5_binary: Any = None,
               inject_config: Any = None) -> bool:
    """Whether the campaign runs on the Ruby memory system: the backend
    says gem5-ruby, the target is a ruby_ structure, the binary is a Ruby
    (MESI_Two_Level) build, or the injection script is the Ruby one
    (inject_config, else the campaign's), whatever the binary is called.
    gem5_launch routes by this, and every check of what the launched
    scripts take reads the same decision."""
    script = inject_config if inject_config is not None else config.get("inject_config")
    return (str(config.get("simulator_backend") or "") == "gem5-ruby"
            or _fault_target(config).startswith("ruby_")
            or "MESI_Two_Level" in str(gem5_binary or "")
            or is_ruby_script(script))


def _is_ruby(config: Mapping[str, Any]) -> bool:
    """A Ruby run by what the configuration says (the binary name is a
    Machine Binding signal gem5_launch also checks)."""
    return ruby_route(config)


def campaign_caches(config: Mapping[str, Any]) -> Dict[str, Any]:
    """Every field of the cache hierarchy gem5 builds for a campaign: what
    the cache_set, cache_way and cache_l2 checks read, so they check the
    caches gem5 is given and not the board's alone."""
    from fim.utils.board import gem5_shape
    return cache_hierarchy(_stated_cache(config, gem5_shape(config)), _is_ruby(config))


# The board property each part of the machine comes from.
_BOARD_PROPERTIES = {"cpu_model": "cpu.model", "cpu_clock": "cpu.clock",
                     "memory_size": "memory.size", "cache_config": "cache"}


def machine_origin(config: Mapping[str, Any], key: str,
                   launch: Optional[Gem5Launch] = None) -> str:
    """Who chose one part of the machine gem5 builds (`key` is cpu_model,
    cpu_clock, cache_config or memory_size): the campaign, the board, a
    Derivation or the package's default. The gem5 twin of
    qemu_launch.cpu_origin."""
    from fim.core.configuration.resolver import origin_of
    from fim.utils.board import gem5_shape
    board = f"board.yaml ({_BOARD_PROPERTIES[key]})"
    origin = origin_of(config, key)
    if origin is not None and origin.source == "derived":
        if not origin.where:            # the loader's Derivation, not the board
            return f"derived from {', '.join(origin.derived_from)}"
        return f"the campaign's {key} over {board}" if key in origin.derived_from else board
    if launch is not None and key == "cpu_model" and launch.cpu_model_reason:
        return f"derived: {launch.cpu_model_reason}"
    # A configuration the Resolver did not see: what it states, the board.
    shape = gem5_shape(config)
    own = config.get(key) not in (None, "", {})
    if own and key == "cache_config" and "cache_config" in shape \
            and _stated_cache(config, shape) != dict(config.get(key)):
        return f"the campaign's {key} over {board}"
    if own:
        return f"the campaign's {key}"
    return board if key in shape else PACKAGE_DEFAULT


def machine_record(launch: Gem5Launch, config: Mapping[str, Any]) -> Dict[str, Any]:
    """The machine gem5 builds and who chose each part of it, for the
    Provenance (the QEMU path records its machine and CPU the same way)."""
    return {
        "cpu": launch.cpu_model,
        "cpu_from": machine_origin(config, "cpu_model", launch),
        "cpu_clock": launch.cpu_clock or DEFAULT_CPU_CLOCK,
        "cpu_clock_from": machine_origin(config, "cpu_clock", launch),
        "caches": _built_caches(launch),
        "caches_from": machine_origin(config, "cache_config", launch),
        "memory": launch.memory_size,
        "memory_from": machine_origin(config, "memory_size", launch),
        "harts": launch.num_cpus,
        "harts_from": _stated_by(config, "num_cores"),
        "memory_backend": _memory_backend_text(launch),
        "memory_backend_from": _stated_by(config, "mem_backend"),
    }


def _built_caches(launch: Gem5Launch) -> Dict[str, Any]:
    """The caches gem5 builds, as the Provenance records them: without L2
    sizes when there is no L2, which would read as one."""
    caches = cache_hierarchy(launch.cache_config, launch.is_ruby)
    if not caches["l2_enabled"]:
        caches = {k: v for k, v in caches.items() if k not in ("l2_size", "l2_assoc")}
    return caches


def _stated_by(config: Mapping[str, Any], key: str) -> str:
    """Who set a machine key the board does not describe (num_cores,
    mem_backend): the campaign, a Derivation or the default."""
    from fim.core.configuration.resolver import origin_of
    origin = origin_of(config, key)
    if origin is None:
        return f"the campaign's {key}" if config.get(key) not in (None, "") else PACKAGE_DEFAULT
    if origin.source == "default":
        return PACKAGE_DEFAULT
    if origin.source == "derived":
        return f"derived from {', '.join(origin.derived_from)}" if origin.derived_from \
            else "derived"
    return f"the campaign's {key}"


def _memory_backend_text(launch: Gem5Launch) -> Optional[str]:
    """The main-memory model when it is not gem5's own DDR3: NVMain with
    its .config, or DRAMsim3 with its .ini."""
    if launch.mem_backend == "nvmain":
        return f"NVMain {Path(launch.nvmain_config).name}" if launch.nvmain_config else "NVMain"
    if launch.mem_backend == "dramsim3":
        return f"DRAMsim3 {Path(launch.dramsim3_ini).name}" if launch.dramsim3_ini \
            else "DRAMsim3"
    return None


def _caches_text(launch: Gem5Launch) -> str:
    caches = cache_hierarchy(launch.cache_config, launch.is_ruby)

    def level(name: str) -> str:
        return f"{caches[name + '_size']} {caches[name + '_assoc']}-way"
    if not caches["l2_enabled"]:
        l2 = "no L2"
    elif cache_hierarchy(launch.cache_config)["l2_enabled"]:
        l2 = f"L2 {level('l2')}"
    else:                               # the board has none; the protocol has
        l2 = f"Ruby's L2 {level('l2')}"
    return f"L1I {level('l1i')}, L1D {level('l1d')}, {l2}, {caches['line_size']} B lines"


def machine_text(launch: Gem5Launch, config: Mapping[str, Any]) -> str:
    """The machine gem5 builds, for the line `hfim run` prints before it
    builds anything, each part followed by who chose it:

        cpu MinorCPU at 1GHz, L1I 32kB 4-way, L1D 32kB 4-way, no L2,
        64 B lines, 256MB memory (board.yaml)

    with the harts when there are more than one, and the main-memory model
    when it is not gem5's own (NVMain, DRAMsim3), each with who set it.
    """
    record = machine_record(launch, config)
    parts = [[f"cpu {record['cpu']}", record["cpu_from"]],
             [record["cpu_clock"], record["cpu_clock_from"]]]
    if record["harts"] > 1:
        parts.append([f"{record['harts']} harts", record["harts_from"]])
    parts += [[_caches_text(launch), record["caches_from"]],
              [f"{record['memory']} memory", record["memory_from"]]]
    if record["memory_backend"]:
        parts.append([record["memory_backend"], record["memory_backend_from"]])
    # One note per run of parts chosen by the same source: every board
    # property is "board.yaml".
    for part in parts:
        part[1] = part[1].split(" (")[0]
    if parts[0][1] == parts[1][1]:
        parts[:2] = [[f"{parts[0][0]} at {parts[1][0]}", parts[0][1]]]
    out, run = [], []
    for i, (text, who) in enumerate(parts):
        run.append(text)
        if i + 1 == len(parts) or parts[i + 1][1] != who:
            out.append(f"{', '.join(run)} ({who})")
            run = []
    return ", ".join(out)


@dataclass(frozen=True)
class Gem5View:
    """Everything the gem5 Consumer acts on, for one campaign: the
    launch values and the injection settings. Built
    by gem5_view() from the resolved configuration and the Simulator
    Install; Gem5SimulatorController reads these fields and no key."""

    launch: Gem5Launch
    fault_target: str
    mem_backend: str
    benchmark_elf: str
    output_dir: str
    observable_outputs: Optional[Dict[str, Any]]
    max_instructions: Any
    fault_model: str
    warmup_instructions: Any
    inject_at_instruction: Any
    cache_set: Any
    cache_way: Any
    dram_error_model: str
    dram_multi_bit_count: int
    dram_row_size: int
    dram_ecc_enabled: bool
    cache_ecc_enabled: bool
    cache_ecc_scope: str
    cache_ecc_policy_l1d: Optional[str]
    cache_ecc_policy_l1i: Optional[str]
    cache_ecc_policy_l2: Optional[str]
    check_bit_fault: bool
    fault_persistence: str
    ruby_target_addr: int
    ruby_target_symbol: str
    gem5_binary: str

    @property
    def cpp_fault_model(self) -> str:
        """The C++ injector's name of the fault model."""
        return "bit_flip" if self.fault_model == "single_bit_flip" else self.fault_model


def gem5_view(config: Mapping[str, Any], simulator=None,
              exists: Callable[[str], bool] = os.path.isfile) -> Gem5View:
    """The gem5 View of a configuration. Defaults are the ones the
    controller used when it read the keys itself."""
    g = config.get
    launch = gem5_launch(config, simulator, exists)
    return Gem5View(
        launch=launch,
        fault_target=g("fault_target", "register"),
        mem_backend=g("mem_backend", "gem5_builtin"),
        benchmark_elf=g("benchmark_elf", "") or g("elf_path", "") or "",
        output_dir=g("output_dir", "") or "",
        observable_outputs=g("observable_outputs") or None,
        max_instructions=g("max_instructions", 0),
        fault_model=g("fault_model", "single_bit_flip"),
        warmup_instructions=g("warmup_instructions", 0),
        inject_at_instruction=g("inject_at_instruction", 0),
        cache_set=g("cache_set"),
        cache_way=g("cache_way"),
        dram_error_model=g("dram_error_model", "none"),
        dram_multi_bit_count=int(g("dram_multi_bit_count", 2)),
        dram_row_size=int(g("dram_row_size", 8192)),
        dram_ecc_enabled=bool(g("dram_ecc_enabled", False)),
        cache_ecc_enabled=bool(g("cache_ecc_enabled", False)),
        cache_ecc_scope=g("cache_ecc_scope", "data"),
        cache_ecc_policy_l1d=g("cache_ecc_policy_l1d"),
        cache_ecc_policy_l1i=g("cache_ecc_policy_l1i"),
        cache_ecc_policy_l2=g("cache_ecc_policy_l2"),
        # Derived from the fault_target prefix unless stated.
        check_bit_fault=bool(g("check_bit_fault",
                               str(g("fault_target", "")).startswith("ecc_parity_"))),
        fault_persistence=g("fault_persistence", "transient"),
        ruby_target_addr=int(g("ruby_target_addr", 0) or 0),
        ruby_target_symbol=g("ruby_target_symbol", "pingpong_var"),
        gem5_binary=launch.gem5_binary or "",
    )
