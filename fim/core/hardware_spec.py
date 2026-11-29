# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The `hardware:` section of board.yaml, for the hardware backend.

A template that runs on a physical board describes, in its board.yaml,
how hfim reaches the board: the GDB server in front of it, how a program
gets onto it, how it is reset, and where its console is. hfim reads
that section here and nowhere else, so core never names a board, a probe,
a loader or a framework.

    hardware:
      station: lab-board-1          # one lock per station; default "<host>:<port>"
      debug:
        host: 127.0.0.1
        port: 3333
        cluster: 1                  # the cpu cluster the GDB target holds
        threads: [1, 2, 3, 4]       # GDB thread of each hart of that cluster
        # or, one GDB port per hart and no halt group in the probe server
        # (hfim halts and resumes the harts itself, hardware breakpoints only):
        # ports: [3344, 3355, 3366, 3377]
        # step: "step"              # with ports: the probe-server command that
        #                           # single-steps one hart in hardware
        # probe_targets: [soc.cpu1, soc.cpu2, soc.cpu3, soc.cpu4]
        # halt_command: "{target} arp_halt"   # with ports: halt one hart by its
        #                           # probe-server name (a no-op on a halted hart)
        halt: group                 # group | single
        max_pc_hits: 50
        breakpoints: hardware       # hardware | software (software only for code in RAM)
        counter: minstret           # retired-instruction counter; or
                                    # {name: mpccr, bits: 32, setup: {mpcer: 0x2, mpcmr: 0x1}}
        boot_timeout: 30            # seconds from reset to fim_init
      probe:
        managed: true               # hfim starts the probe server (loopback only)
        config: probe/board.cfg     # relative to board.yaml
      load:
        method: gdb_load            # gdb_load | command | none
        run: null                   # the command, for method: command
        entry: null                 # pc for every thread; default the ELF entry
        set_pc: true                # default false for method none: a board that
                                    # boots from flash runs its own boot code
      reset:
        soft: {method: gdb, run: "reset halt"}
        hard: {method: command, run: "./tools/power-cycle.sh", settle_seconds: 10}
        soft_attempts: 2
      console:
        kind: serial                # serial | tcp | none
        device: /dev/serial/by-id/...
        baud: 115200
      golden_repeats: 5
      host: {...}                   # what the machine the board is plugged into
                                    # needs; read by hfim doctor (station_host.py)

A campaign may override any key with the same layout under its own
`hardware:` key (for example another host for the same board).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fim.utils.board import board as _board

HALT_POLICIES = ("group", "single")
LOAD_METHODS = ("gdb_load", "command", "none")
RESET_METHODS = ("gdb", "command", "manual")
CONSOLE_KINDS = ("serial", "tcp", "none")
BREAKPOINT_KINDS = ("hardware", "software")
_LOOPBACK = ("127.0.0.1", "localhost", "::1")


class HardwareSpecError(ValueError):
    """The hardware section is missing or wrong; the message names the key."""


@dataclass(frozen=True)
class ResetStep:
    method: str
    run: Optional[str] = None
    settle_seconds: float = 0.0


@dataclass(frozen=True)
class HardwareSpec:
    host: str
    port: int
    cluster: int
    threads: List[int]
    halt: str = "group"
    # One GDB port per hart (hfim does the group halt); empty when one
    # port serves the whole cluster.
    ports: List[int] = field(default_factory=list)
    # With ports: the monitor command that single-steps the connection's
    # hart in hardware, to move a hart off a breakpoint.
    step_command: Optional[str] = None
    # With ports: each hart's name in the probe server, and the command that
    # halts one hart by name ({target}). A GDB interrupt can cross a stop
    # the hart makes on its own; the probe server's halt of a halted hart
    # is a no-op.
    probe_targets: List[str] = field(default_factory=list)
    halt_command: Optional[str] = None
    max_pc_hits: int = 50
    breakpoints: str = "hardware"
    counter_name: str = "minstret"
    counter_bits: int = 64
    counter_setup: Dict[str, int] = field(default_factory=dict)
    boot_timeout: float = 30.0
    probe_managed: bool = False
    probe_config: Optional[str] = None
    load_method: str = "gdb_load"
    load_run: Optional[str] = None
    entry: Optional[int] = None
    set_pc: bool = True
    soft_reset: ResetStep = field(default_factory=lambda: ResetStep("gdb", "reset halt"))
    hard_reset: Optional[ResetStep] = None
    soft_attempts: int = 2
    console_kind: str = "none"
    console_device: Optional[str] = None
    console_baud: int = 115200
    console_host: Optional[str] = None
    console_port: Optional[int] = None
    golden_repeats: int = 5
    station: str = ""
    base_dir: str = "."

    def thread_for(self, core: int) -> int:
        """The GDB thread of hart `core` (numbered within the cluster)."""
        if not 0 <= core < len(self.threads):
            raise HardwareSpecError(
                f"hardware.debug.threads has {len(self.threads)} entries, "
                f"no thread for target_core {core}")
        return self.threads[core]

    def resolve(self, path: Optional[str]) -> Optional[str]:
        """A path from board.yaml, made absolute against board.yaml's directory."""
        if not path:
            return path
        path = os.path.expanduser(path)
        return path if os.path.isabs(path) else os.path.join(self.base_dir, path)


def _merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _sub(section: Dict[str, Any], name: str) -> Dict[str, Any]:
    value = section.get(name) or {}
    if not isinstance(value, dict):
        raise HardwareSpecError(f"hardware.{name} must be a mapping")
    return value


def _int(value: Any, key: str) -> int:
    try:
        if isinstance(value, str):
            return int(value, 0)
        if isinstance(value, bool):
            raise TypeError
        return int(value)
    except (TypeError, ValueError):
        raise HardwareSpecError(f"hardware.{key} must be an integer, got {value!r}") from None


def _step(value: Any, key: str) -> ResetStep:
    if not isinstance(value, dict):
        raise HardwareSpecError(f"hardware.reset.{key} must be a mapping")
    method = value.get("method")
    if method not in RESET_METHODS:
        raise HardwareSpecError(
            f"hardware.reset.{key}.method must be one of {', '.join(RESET_METHODS)}, got {method!r}")
    if key == "hard" and method == "gdb":
        raise HardwareSpecError(
            "hardware.reset.hard cannot use method gdb: a hard reset powers the "
            "board off, debug probe included, so it runs with the debug link closed "
            "(method command or manual)")
    run = value.get("run")
    if method in ("gdb", "command") and not run:
        raise HardwareSpecError(f"hardware.reset.{key}.run is required for method {method}")
    return ResetStep(method=method, run=run,
                     settle_seconds=float(value.get("settle_seconds", 0) or 0))


def from_sections(section: Dict[str, Any], base_dir: str = ".") -> HardwareSpec:
    """Validate a `hardware:` mapping and return the spec."""
    if not isinstance(section, dict) or not section:
        raise HardwareSpecError(
            "backend hardware needs a hardware: section in board.yaml "
            "(debug, load, reset, console)")
    # host is the station's needs, checked by hfim doctor (station_host.py),
    # not part of how a run reaches the board.
    known = {"station", "debug", "probe", "load", "reset", "console", "golden_repeats", "host"}
    unknown = sorted(set(section) - known)
    if unknown:
        raise HardwareSpecError(f"unknown key hardware.{unknown[0]}")

    debug = _sub(section, "debug")
    if "host" not in debug:
        raise HardwareSpecError("hardware.debug.host is required")
    host = str(debug["host"])
    ports: List[int] = []
    if "ports" in debug:
        if "port" in debug:
            raise HardwareSpecError(
                "hardware.debug.port and hardware.debug.ports exclude each other: one "
                "port for the whole cluster, or one port per hart")
        if not isinstance(debug["ports"], list) or not debug["ports"]:
            raise HardwareSpecError("hardware.debug.ports must be a non-empty list")
        ports = [_int(p, "debug.ports") for p in debug["ports"]]
        port = ports[0]
        threads = debug.get("threads", list(range(1, len(ports) + 1)))
    else:
        for key in ("port", "threads"):
            if key not in debug:
                raise HardwareSpecError(f"hardware.debug.{key} is required")
        port = _int(debug["port"], "debug.port")
        threads = debug["threads"]
    if not isinstance(threads, list) or not threads:
        raise HardwareSpecError("hardware.debug.threads must be a non-empty list")
    threads = [_int(t, "debug.threads") for t in threads]
    if ports and len(threads) != len(ports):
        raise HardwareSpecError(
            f"hardware.debug.threads has {len(threads)} entries for "
            f"{len(ports)} ports; one thread id per hart")
    halt = debug.get("halt", "group")
    if halt not in HALT_POLICIES:
        raise HardwareSpecError(
            f"hardware.debug.halt must be one of {', '.join(HALT_POLICIES)}, got {halt!r}")

    breakpoints = debug.get("breakpoints", "hardware")
    if breakpoints not in BREAKPOINT_KINDS:
        raise HardwareSpecError(
            f"hardware.debug.breakpoints must be one of {', '.join(BREAKPOINT_KINDS)}, "
            f"got {breakpoints!r}")
    step_command = debug.get("step")
    if ports and not step_command:
        raise HardwareSpecError(
            "hardware.debug.step is required with hardware.debug.ports: the probe-server "
            "command that single-steps one hart in hardware. GDB steps past a breakpoint "
            "with a breakpoint instruction in shared memory, which the other harts hit")
    probe_targets = [str(t) for t in (debug.get("probe_targets") or [])]
    halt_command = debug.get("halt_command")
    if ports:
        if len(probe_targets) != len(ports):
            raise HardwareSpecError(
                f"hardware.debug.probe_targets needs one probe-server target name per "
                f"port ({len(ports)}), got {len(probe_targets)}")
        if not halt_command or "{target}" not in str(halt_command):
            raise HardwareSpecError(
                "hardware.debug.halt_command is required with hardware.debug.ports: the "
                "probe-server command that halts one hart by name, with {target} in it. "
                "A GDB interrupt can cross a stop the hart makes on its own")
    if ports and breakpoints != "hardware":
        raise HardwareSpecError(
            "hardware.debug.breakpoints must be hardware with hardware.debug.ports: a "
            "software breakpoint is written to shared memory, and a second GDB would "
            "save it as the original instruction")

    counter = debug.get("counter", "minstret")
    if isinstance(counter, str):
        counter = {"name": counter}
    if not isinstance(counter, dict) or not counter.get("name"):
        raise HardwareSpecError("hardware.debug.counter must be a register name or {name, bits, setup}")
    counter_bits = _int(counter.get("bits", 64), "debug.counter.bits")
    if counter_bits not in (32, 64):
        raise HardwareSpecError("hardware.debug.counter.bits must be 32 or 64")
    setup = counter.get("setup") or {}
    if not isinstance(setup, dict):
        raise HardwareSpecError("hardware.debug.counter.setup must map register names to values")
    counter_setup = {str(k): _int(v, f"debug.counter.setup.{k}") for k, v in setup.items()}

    probe = _sub(section, "probe")
    managed = bool(probe.get("managed", host in _LOOPBACK))
    if managed and host not in _LOOPBACK:
        raise HardwareSpecError(
            "hardware.probe.managed is true but hardware.debug.host is not "
            "this machine; hfim starts a probe server only on loopback")

    load = _sub(section, "load")
    load_method = load.get("method", "gdb_load")
    if load_method not in LOAD_METHODS:
        raise HardwareSpecError(
            f"hardware.load.method must be one of {', '.join(LOAD_METHODS)}, got {load_method!r}")
    if load_method == "command" and not load.get("run"):
        raise HardwareSpecError("hardware.load.run is required for method command")
    entry = load.get("entry")

    reset = _sub(section, "reset")
    soft = _step(reset.get("soft", {"method": "gdb", "run": "reset halt"}), "soft")
    hard = _step(reset["hard"], "hard") if reset.get("hard") else None

    console = _sub(section, "console")
    kind = console.get("kind", "none")
    if kind not in CONSOLE_KINDS:
        raise HardwareSpecError(
            f"hardware.console.kind must be one of {', '.join(CONSOLE_KINDS)}, got {kind!r}")
    if kind == "serial" and not console.get("device"):
        raise HardwareSpecError("hardware.console.device is required for kind serial")
    if kind == "tcp" and not (console.get("host") and console.get("port")):
        raise HardwareSpecError("hardware.console.host and .port are required for kind tcp")

    repeats = _int(section.get("golden_repeats", 5), "golden_repeats")
    if repeats < 1:
        raise HardwareSpecError("hardware.golden_repeats must be at least 1")

    return HardwareSpec(
        host=host, port=port,
        cluster=_int(debug.get("cluster", 0), "debug.cluster"),
        threads=threads, halt=halt, ports=ports,
        step_command=str(step_command) if step_command else None,
        probe_targets=probe_targets,
        halt_command=str(halt_command) if halt_command else None,
        max_pc_hits=_int(debug.get("max_pc_hits", 50), "debug.max_pc_hits"),
        breakpoints=breakpoints,
        counter_name=str(counter["name"]), counter_bits=counter_bits,
        counter_setup=counter_setup,
        boot_timeout=float(debug.get("boot_timeout", 30)),
        probe_managed=managed, probe_config=probe.get("config"),
        load_method=load_method, load_run=load.get("run"),
        entry=_int(entry, "load.entry") if entry is not None else None,
        set_pc=bool(load.get("set_pc", load_method != "none")),
        soft_reset=soft, hard_reset=hard,
        soft_attempts=max(1, _int(reset.get("soft_attempts", 2), "reset.soft_attempts")),
        console_kind=kind, console_device=console.get("device"),
        console_baud=_int(console.get("baud", 115200), "console.baud"),
        console_host=console.get("host"),
        console_port=_int(console["port"], "console.port") if console.get("port") else None,
        golden_repeats=repeats,
        station=str(section.get("station") or f"{host}:{port}"),
        base_dir=base_dir,
    )


def hardware_spec(config: Dict[str, Any]) -> HardwareSpec:
    """The hardware spec of a campaign: board.yaml's section, then the
    campaign's own `hardware:` overrides."""
    from fim.core.hardware_view import hardware_view
    from fim.utils.board_view import board_settings
    board = board_settings(config)
    spec_path = board.board_spec
    base_dir = os.path.dirname(os.path.abspath(spec_path)) if spec_path else os.getcwd()
    section = _board(board).get("hardware") or {}
    if not isinstance(section, dict):
        raise HardwareSpecError("hardware: in board.yaml must be a mapping")
    return from_sections(_merge(section, hardware_view(config).hardware), base_dir)
