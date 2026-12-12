# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a board declares about itself, read from the template's board.yaml.

The core makes no assumption about any board. A template states what its
platform needs under `emulation:` and `cpu:` in its board.yaml, and the
core applies that; a board that declares nothing runs exactly as before.

    emulation:
      timing: icount        # guest clock from instructions, not the host
      icount_shift: 1       # 2**shift ns per instruction (or cpu.clock_hz)
      exit_device: none     # none | sifive_test | psci
      boot_seconds: 30      # longest reasonable wait for the program
      uart_lsr: 0x10000005  # 16550 line status register (serial_pty checkpoints)
      requires_qemu_patches: [sdhci-v4-sdma]   # fixes the QEMU build must carry
    cpu:
      clusters: 2           # >1: one gdb inferior per cluster
      clock_hz: 600000000
      harts:                # cluster: which inferior each hart is in
        - {hart: 0, cluster: 0}
        - {hart: 1, cluster: 1}

A gem5 run reads the board's `cpu.model`, `cpu.clock`, `memory.size` and
`cache:` section instead (gem5_shape); `emulation:` is QEMU's alone.

Where the board.yaml is: the config's `board_spec`, else the `board:` of
the `hfim.yaml` found in the config's directory or a parent of it.

A board that declares neither `cpu.clusters` nor `emulation.exit_device`
but sets `firmware_path` gets the behaviour inferred from firmware_path
alone (one warning per process), so a template whose board.yaml does not
declare them keeps working.
"""
from __future__ import annotations

import math
import os
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional

from fim.utils.board_view import board_settings

_LEGACY_WARNED = False


def find_board_spec(config_path: str) -> Optional[str]:
    """The board.yaml named by the hfim.yaml above a config, or None. The
    Resolver derives board_spec the same way; the template is read through
    the configuration package's one reader of it."""
    from fim.core.configuration.sources import read_template
    template = read_template(config_path)
    if template is None:
        return None
    board = template.data.get("board")
    if isinstance(board, str) and board:
        path = (Path(template.path).parent / board).resolve()
        return str(path) if path.is_file() else None
    return None


def check_board_file(path: str) -> None:
    """Refuse every board.yaml property that nothing reads and that is not
    declared descriptive (fim.core.configuration.schema.BOARD), so a misspelt
    `emulation.timming` is not taken as a setting. A
    property or section whose name starts with `x_` is a note and is kept."""
    from fim.core.artifacts.classification import board_property_known
    from fim.core.configuration.schema import ANNOTATION_PREFIX
    from fim.utils.config import ConfigValidationError
    for section, body in _load(os.path.abspath(path)).items():
        if str(section).startswith(ANNOTATION_PREFIX):
            continue
        props = ([f"{section}.{k}" for k in body
                  if not str(k).startswith(ANNOTATION_PREFIX)] if isinstance(body, dict)
                 else [str(section)])
        for prop in props:
            if not board_property_known(prop):
                raise ConfigValidationError(
                    f"{path}: {prop} is read by nothing in HFIM and is not a declared "
                    f"description of the board. If it is a note, start its name "
                    f"with '{ANNOTATION_PREFIX}'; if it is meant to set something, "
                    f"check its spelling.")


def _load(path: str) -> Dict[str, Any]:
    from fim.core.configuration.sources import read_board
    return read_board(path)


def board(config) -> Dict[str, Any]:
    """The board.yaml contents for this config, {} when there is none."""
    spec = board_settings(config).board_spec
    return _load(os.path.abspath(spec)) if spec else {}


def _section(s, name: str) -> Dict[str, Any]:
    value = board(s).get(name)
    return value if isinstance(value, dict) else {}


def _legacy(s, what: str) -> bool:
    """firmware_path standing in for an undeclared board property."""
    global _LEGACY_WARNED
    if not board_settings(s).firmware_path:
        return False
    if not _LEGACY_WARNED:
        _LEGACY_WARNED = True
        warnings.warn(
            f"board.yaml does not declare {what}; inferring it from "
            f"firmware_path. Declare cpu.clusters and emulation.exit_device "
            f"in the template's board.yaml.", stacklevel=3)
    return True


def clusters(config: Dict[str, Any]) -> int:
    """How many gdb inferiors (CPU clusters) the machine has."""
    s = board_settings(config)
    declared = _section(s, "cpu").get("clusters")
    if declared is not None:
        return int(declared)
    return 2 if _legacy(s, "cpu.clusters") and s.num_cores > 1 else 1


def multi_cluster(config: Dict[str, Any]) -> bool:
    """More than one cluster: gdb binds each as its own inferior, resumes
    them all (schedule-multiple) and detects stops by polling."""
    return clusters(config) > 1


def has_exit_device(config: Dict[str, Any]) -> bool:
    """Whether QEMU exits on its own when the program calls fim_exit."""
    s = board_settings(config)
    declared = _section(s, "emulation").get("exit_device")
    if declared is not None:
        return str(declared).lower() != "none"
    return not _legacy(s, "emulation.exit_device")


def boot_seconds(config: Dict[str, Any]) -> Optional[float]:
    """Longest reasonable wait before the program runs, if declared."""
    s = board_settings(config)
    value = _section(s, "emulation").get("boot_seconds")
    return float(value) if value is not None else None


def uart_lsr(config: Dict[str, Any]) -> Optional[int]:
    """The address of the board's 16550 UART line status register, if
    declared (emulation.uart_lsr, an integer or a hex string)."""
    s = board_settings(config)
    value = _section(s, "emulation").get("uart_lsr")
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"board.yaml emulation.uart_lsr must be an address, got {value!r}")
    try:
        return int(value, 0) if isinstance(value, str) else int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"board.yaml emulation.uart_lsr must be an address, got {value!r}") from None


def icount_args(config: Dict[str, Any]) -> List[str]:
    """QEMU arguments for a board that wants an instruction-driven clock.

    emulation.timing: icount, with emulation.icount_shift, or cpu.clock_hz
    from which the nearest shift is taken (QEMU counts 2**shift ns per
    instruction, so only powers of two are possible). [] otherwise.
    """
    s = board_settings(config)
    emu = _section(s, "emulation")
    if str(emu.get("timing", "")).lower() != "icount":
        return []
    shift = emu.get("icount_shift")
    if shift is None:
        hz = _section(s, "cpu").get("clock_hz")
        if not hz:
            raise ValueError(
                "board.yaml sets emulation.timing: icount but neither "
                "emulation.icount_shift nor cpu.clock_hz")
        shift = max(0, round(math.log2(1e9 / float(hz))))
    return ["-icount", f"shift={int(shift)},align=off,sleep=off"]


def machine_shape(config: Dict[str, Any]) -> Dict[str, Any]:
    """The QEMU machine board.yaml declares: emulation.qemu_machine,
    emulation.qemu_cpu and emulation.qemu_memory. A board that states its
    QEMU machine also gives its hart count, from cpu.harts; a board that
    does not keeps the campaign's default of one hart, since its cpu.harts
    then describes the silicon, not what QEMU starts. Keys the board does
    not state are left out; a campaign's own value comes first."""
    s = board_settings(config)
    emulation = _section(s, "emulation")
    stated = {k: str(emulation[k]) for k in ("qemu_machine", "qemu_cpu", "qemu_memory")
              if emulation.get(k) not in (None, "")}
    count = total_harts(config) if "qemu_machine" in stated else None
    return {**stated, **({"num_cores": count} if count else {})}


def gem5_shape(config: Dict[str, Any]) -> Dict[str, Any]:
    """The machine board.yaml declares for gem5, as the
    Settings the gem5 launch reads: cpu.model as cpu_model, cpu.clock as
    cpu_clock, memory.size as memory_size, and the cache section as
    cache_config (cache.line_size, each level's size and associativity,
    and whether there is an L2: a cache section that names no l2, or says
    `l2: {enabled: false}`, has none). Keys the board does not state are
    left out; a campaign's own value comes first. emulation: is QEMU's and
    is not read here."""
    s = board_settings(config)
    stated = {
        "cpu_model": _section(s, "cpu").get("model"),
        "cpu_clock": _section(s, "cpu").get("clock"),
        "memory_size": _section(s, "memory").get("size"),
        "cache_config": _gem5_caches(_section(s, "cache")),
    }
    return {k: v if isinstance(v, dict) else str(v) for k, v in stated.items()
            if v not in (None, "")}


def _gem5_caches(cache: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The cache_config fields a board.yaml cache section states, or None
    when it has no cache section."""
    if not cache:
        return None
    fields: Dict[str, Any] = {}
    if cache.get("line_size"):
        fields["line_size"] = int(cache["line_size"])
    for level in ("l1i", "l1d", "l2"):
        spec = cache.get(level) if isinstance(cache.get(level), dict) else {}
        if level == "l2":
            fields["l2_enabled"] = bool(spec) and spec.get("enabled", True) is not False
            if not fields["l2_enabled"]:
                continue
        if spec.get("size"):
            fields[f"{level}_size"] = str(spec["size"])
        if spec.get("assoc"):
            fields[f"{level}_assoc"] = int(spec["assoc"])
    return fields


def total_harts(config: Dict[str, Any]) -> Optional[int]:
    """How many harts board.yaml's cpu.harts lists: one entry per hart, or
    a count per cluster ([1, 4] is five), or a single number."""
    harts = _cpu_harts(config)
    if isinstance(harts, bool):
        return None
    if isinstance(harts, int):
        return harts if harts > 0 else None
    if isinstance(harts, list) and harts:
        if all(isinstance(h, int) and not isinstance(h, bool) for h in harts):
            return sum(harts) or None
        return len(harts)
    return None


def required_qemu_patches(config: Dict[str, Any]) -> List[str]:
    """Named QEMU fixes this board needs (emulation.requires_qemu_patches)."""
    s = board_settings(config)
    value = _section(s, "emulation").get("requires_qemu_patches") or []
    return [str(v) for v in value]


def check_qemu_patches(config: Dict[str, Any], package: Optional[Dict[str, Any]]) -> Optional[str]:
    """Whether the QEMU this run uses carries the fixes the board needs.

    `package` is the simulator package's manifest (its `qemu_patches`
    list), or None when QEMU came from qemu_path or the toolchain config.
    Raises ValueError when a package lacks a required fix; returns a
    warning string when there is no package to ask; None when all is well.
    """
    needed = required_qemu_patches(config)
    if not needed:
        return None
    if package is None:
        return (f"board.yaml requires QEMU fixes {needed}; this QEMU is not "
                f"from a simulator package, so that cannot be checked. Run on "
                f"a build that carries them (simulator: hfim-sim-qemu@...).")
    have = set(str(p) for p in (package.get("qemu_patches") or []))
    missing = [p for p in needed if p not in have]
    if missing:
        # A package is installed from its release tag, so a fix arrives
        # with a release: a rebuild of the same version installs the same
        # tag, still without the fix, so the message does not advise one.
        name = package.get('name')
        raise ValueError(
            f"board.yaml requires QEMU fixes {missing}, which "
            f"{name}@{package.get('version')} does not carry. A release of "
            f"{name} that carries them is needed: if the template pins one, "
            f"`hfim template update` then `hfim setup` installs it; "
            f"`hfim sim install {name}` installs the newest release.")
    return None


def cluster_harts(config: Dict[str, Any], cluster: int) -> Optional[int]:
    """How many harts board.yaml places in `cluster`, or None when its
    cpu.harts entries do not say which cluster they belong to."""
    harts = _cpu_harts(config)
    if not isinstance(harts, list) or not harts:
        return None
    if not all(isinstance(h, dict) and "cluster" in h for h in harts):
        return None
    return sum(1 for h in harts if int(h["cluster"]) == cluster)


def _cpu_harts(config: Dict[str, Any]) -> Any:
    """board.yaml's cpu.harts as written: a list of harts, a count per
    cluster, or a number."""
    s = board_settings(config)
    return _section(s, "cpu").get("harts")


def core_candidates(config: Dict[str, Any]) -> List[int]:
    """The harts, numbered within target_cluster, a campaign may inject into.

    target_core: 2        -> [2]
    target_core: [0, 2]   -> [0, 2]
    target_core: random, or unset with num_cores > 1 -> every hart of
        target_cluster: those board.yaml assigns to it, or all num_cores
        on a single-cluster machine. A multi-cluster board has to say
        which harts are in which cluster, or the config names them.
    Single-core campaigns get [0].
    """
    s = board_settings(config)
    value = s.target_core
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value]
    num_cores = s.num_cores
    if num_cores <= 1:
        return [0]
    cluster = s.target_cluster
    count = cluster_harts(s, cluster)
    if count is None:
        if multi_cluster(s):
            raise ValueError(
                f"target_core is random (the default with num_cores > 1), "
                f"but board.yaml does not say which harts are in cluster "
                f"{cluster}. Give each cpu.harts entry a cluster, or set "
                f"target_core to a hart or a list of harts.")
        count = num_cores
    if count < 1:
        raise ValueError(f"board.yaml places no hart in cluster {cluster}")
    return list(range(count))


def hart_name(config: Dict[str, Any], cluster: int, index: int) -> Optional[str]:
    """The name board.yaml gives the index-th hart of a cluster (cpu.harts
    entries' `core`, e.g. U54_2), or None when it gives none."""
    harts = _cpu_harts(config)
    if not isinstance(harts, list):
        return None
    members = [h for h in harts if isinstance(h, dict) and "cluster" in h
               and int(h["cluster"]) == cluster]
    if 0 <= index < len(members) and members[index].get("core"):
        return str(members[index]["core"])
    return None


def cluster_hart_ids(config: Dict[str, Any], cluster: int) -> Optional[List[int]]:
    """The hart ids board.yaml gives the harts of a cluster, in order
    (target_core i is the i-th), or None when it gives none."""
    harts = _cpu_harts(config)
    if not isinstance(harts, list):
        return None
    members = [h for h in harts if isinstance(h, dict) and "cluster" in h
               and int(h["cluster"]) == cluster]
    if not members or not all("hart" in h for h in members):
        return None
    return [int(h["hart"]) for h in members]


def harts_per_injection(config: Dict[str, Any]) -> int:
    """The simulated harts of one injection run: `cpu.cores` of board.yaml.

    QEMU runs one host thread per hart, so this is also the number of host
    cores one injection needs. A board that declares no `cpu.cores` runs
    the config's `num_cores` harts (the -smp the controller passes).
    """
    s = board_settings(config)
    declared = _section(s, "cpu").get("cores")
    if declared is not None:
        return max(1, int(declared))
    return max(1, s.num_cores)


def concurrency_cap(host_cores: int, workers: int, harts: int) -> int:
    """How many injections of one Submission a Server runs at the same time.

    floor(min(host cores, account workers) / Harts per Injection), at
    least 1. The HSS boot is timed by the wall clock, so oversubscription
    shows up as false hangs (24 workers with 5 threads each on 64 cores
    hung 10% of boots). The cap needs no new key: the data is board.yaml's.
    """
    return max(1, min(int(host_cores), int(workers)) // max(1, int(harts)))
