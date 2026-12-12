# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The QEMU View.

Everything a QEMU launch takes from configuration, for the golden run and
every injection alike: the machine, the CPU, RAM, cores, how it boots, the
serial line and the extra arguments. The CPU and machine follow one chain:
the ELF's arch (a Build Output), then what the simulator package says its
build implements (Machine Binding), then a stated qemu_cpu / qemu_machine.
The campaign and the golden each wrote that chain out; qemu_launch() is
now its only copy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple


@dataclass(frozen=True)
class QemuLaunch:
    machine: str
    cpu: str
    memory: str
    serial_pty: bool
    num_cores: int
    firmware_path: Optional[str]
    firmware_entry: Any
    sd_image_path: Optional[str]
    guest_uart_serial: Optional[str]
    extra_args: Tuple[str, ...]
    # One instruction per translation block for a run that stops at an
    # instruction count (off with HFIM_NO_ONE_INSN_PER_TB=1, an Execution
    # Setup Input of the Golden Record).
    precise_stops: bool = True

    def controller_kwargs(self) -> Dict[str, Any]:
        """Keyword arguments for QEMUController(...)."""
        return {
            "machine": self.machine,
            "cpu": self.cpu,
            "memory": self.memory,
            "serial_pty": self.serial_pty,
            "num_cores": self.num_cores,
            "firmware_path": self.firmware_path,
            "firmware_entry": self.firmware_entry,
            "sd_image_path": self.sd_image_path,
            "guest_uart_serial": self.guest_uart_serial,
            "extra_args": list(self.extra_args),
            "precise_stops": self.precise_stops,
        }


@dataclass(frozen=True)
class QemuSession:
    """What QEMUSimulatorController.setup is given: its own keyword set
    (qemu_binary, gdb_binary, benchmark_name, checkpoint_base_dir, snapshot
    and plugin options) besides the Settings it shares with a campaign."""
    elf_path: Optional[str]
    qemu_binary: str
    gdb_binary: str
    gdb_port: int
    qmp_port: int
    machine: str
    cpu: str
    memory: str
    working_dir: Optional[str]
    snapshot_file: Optional[str]
    snapshot_mode: bool
    plugin_path: Optional[str]
    plugin_args: Optional[str]
    serial_pty: bool
    arch: str
    benchmark_name: Optional[str]
    checkpoint_base_dir: str


def _package_archs(params: Mapping[str, Any]) -> Mapping[str, Mapping[str, Any]]:
    """The machine and CPU per arch that the pinned simulator package says
    its build implements; {} when no package is pinned or it cannot be
    resolved (the Simulator Install refuses that one, with the reason)."""
    if not params.get("simulator"):
        return {}
    from fim import __version__
    from fim.core.simulator_manifest import SimulatorManifestError, resolve_simulator
    try:
        sim = resolve_simulator(params, __version__)
    except SimulatorManifestError:
        return {}
    return sim.archs if sim is not None else {}


def qemu_session(params: Mapping[str, Any]) -> QemuSession:
    """What QEMUSimulatorController.setup launches. Its own `machine` and
    `cpu` and `memory` keys come first; otherwise they follow the chain the
    campaign and the golden run use (qemu_launch): the campaign's
    qemu_machine / qemu_cpu / qemu_memory, the board's, then the pinned
    package's entry for the ELF's arch, then the toolchain table's."""
    g = params.get
    machine, cpu, memory = g("machine"), g("cpu"), g("memory")
    if not (machine and cpu and memory):
        from fim.utils.elf_parser import detect_elf_arch
        elf = params.get("elf_path")
        _, default_machine, default_cpu = default_machine_cpu(
            detect_elf_arch(elf) if elf else {}, _package_archs(params))
        view = qemu_launch(params, default_machine, default_cpu)
        machine, cpu = machine or view.machine, cpu or view.cpu
        memory = memory or view.memory
    return QemuSession(
        # Required, as setup has always required them (KeyError).
        elf_path=params["elf_path"], qemu_binary=params["qemu_binary"],
        gdb_binary=params["gdb_binary"],
        gdb_port=g("gdb_port", 1234), qmp_port=g("qmp_port", 4444),
        machine=machine, cpu=cpu, memory=memory,
        working_dir=g("working_dir"), snapshot_file=g("snapshot_file"),
        snapshot_mode=g("snapshot_mode", False), plugin_path=g("plugin_path"),
        plugin_args=g("plugin_args"), serial_pty=g("serial_pty", False),
        arch=g("arch", "riscv64"), benchmark_name=g("benchmark_name"),
        checkpoint_base_dir=g("checkpoint_base_dir", "golden"))


def qmp_retries() -> int:
    """HFIM_QMP_RETRIES, else 150: how many times to try the QMP socket of a
    QEMU that is still starting (process wiring, changes no result)."""
    import os
    return int(os.environ.get("HFIM_QMP_RETRIES", "150"))


def precise_stops_on(environ: Optional[Mapping[str, str]] = None) -> bool:
    """HFIM_NO_ONE_INSN_PER_TB=1 turns the precise stops off: the escape
    hatch for measuring what they cost."""
    import os
    environ = os.environ if environ is None else environ
    return environ.get("HFIM_NO_ONE_INSN_PER_TB") != "1"


def default_machine_cpu(elf_arch: Optional[Mapping[str, Any]],
                        package_archs: Optional[Mapping[str, Mapping[str, Any]]] = None
                        ) -> Tuple[str, str, str]:
    """(arch name, machine, cpu) before the campaign states either: the
    ELF's arch, with the package's own machine and cpu for that arch over
    the toolchain table's guess."""
    elf_arch = elf_arch or {}
    name = elf_arch.get("name", "riscv64")
    machine = elf_arch.get("machine", "virt")
    cpu = elf_arch.get("cpu", "rv64")
    spec = (package_archs or {}).get(name) or {}
    return name, spec.get("machine") or machine, spec.get("cpu") or cpu


def cpu_origin(config: Mapping[str, Any]) -> str:
    """Who asked for the CPU a run boots: the campaign's qemu_cpu, else
    the board's emulation.qemu_cpu, else the simulator package's default."""
    from fim.core.configuration.resolver import origin_of
    from fim.utils.board import machine_shape
    origin = origin_of(config, "qemu_cpu")
    if origin is not None and origin.source == "derived":
        return "board.yaml (emulation.qemu_cpu)"    # the resolver took it from the board
    if config.get("qemu_cpu") not in (None, ""):
        return "the campaign's qemu_cpu"
    if "qemu_cpu" in machine_shape(dict(config)):
        return "board.yaml (emulation.qemu_cpu)"
    return "the simulator package's default"


def _extra_args(config: Mapping[str, Any]) -> Tuple[str, ...]:
    """The board's own clock arguments (board.yaml emulation.timing), then
    the config's qemu_args; a config that passes its own -icount wins."""
    from fim.utils.board import icount_args
    extra = [str(a) for a in (config.get("qemu_args") or [])]
    if "-icount" in extra:
        return tuple(extra)
    return tuple(icount_args(config) + extra)


def qemu_launch(config: Mapping[str, Any], default_machine: str,
                default_cpu: str) -> QemuLaunch:
    """The QEMU View of a configuration, given the machine and CPU the
    configuration falls back to (default_machine_cpu). The machine, CPU,
    memory and hart count come from the campaign when it states them, else
    from the board (board.yaml emulation:, cpu.harts), else the default."""
    from fim.utils.board import machine_shape
    g = config.get
    board = machine_shape(dict(config))

    def stated(key: str, default: Any) -> Any:
        value = g(key)
        return value if value not in (None, "") else board.get(key, default)

    return QemuLaunch(
        machine=stated("qemu_machine", default_machine),
        cpu=stated("qemu_cpu", default_cpu),
        # microchip-icicle-kit rejects less than 1.5G; the PolarFire board
        # states qemu_memory: 2G.
        memory=stated("qemu_memory", "256M"),
        serial_pty=bool(g("serial_pty", False)),
        # An SMP guest hangs at boot under fewer harts than it was built for.
        num_cores=int(stated("num_cores", 1)),
        firmware_path=g("firmware_path"),
        firmware_entry=g("firmware_entry"),
        sd_image_path=g("sd_image_path"),
        guest_uart_serial=g("guest_uart_serial"),
        # On the golden as on each injection: a timing flag such as -icount
        # changes what the guest does.
        extra_args=_extra_args(config),
        precise_stops=precise_stops_on(),
    )
