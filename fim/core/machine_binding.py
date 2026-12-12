# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Simulator Machine Binding.

Which simulator binary this machine runs for a campaign, decided once, by
one rule, for everything that needs it: the Golden Run, the campaign, the
gem5 launch and the Simulator Install fingerprint of the Records. Before
this step the fingerprint, the golden and the campaign each had their own
order, so a campaign with no `simulator:` and no `qemu_path` could be
fingerprinted against one QEMU and run on another.

QEMU: the campaign's qemu_path, else the packaged simulator it names, else
the toolchain profile for the ELF's architecture (toolchains.json), else
the machine default (FIM_QEMU_BINARY, the installed hfim-sim-qemu, PATH).

gem5: the packaged simulator's binary for the route, else the campaign's
gem5_binary, else FIM_GEM5_BINARY, else build/RISCV/gem5.opt.

A campaign names a package or a binary path, not both (the Resolver refuses
`simulator:` with `qemu_path` or `gem5_binary`).

The packaged simulator is resolved by the caller (resolve_simulator) and
handed in, so a pinned package that does not resolve stays an error where it
was one.
"""

from __future__ import annotations

import functools
import os
import subprocess
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Tuple


@dataclass(frozen=True)
class PackageRequest:
    """The packages a campaign names and how it asks for them to run:
    `simulator` / `probe` (name@version), a manifest path for either, and
    the Simulator Form it states (`runtime`). simulator_manifest resolves
    them against what this machine has installed."""
    simulator: Optional[str] = None
    simulator_manifest: Optional[str] = None
    runtime: Optional[str] = None
    probe: Optional[str] = None
    probe_manifest: Optional[str] = None


def package_request(config) -> PackageRequest:
    if isinstance(config, PackageRequest):
        return config
    g = (config or {}).get
    return PackageRequest(simulator=g("simulator"), simulator_manifest=g("simulator_manifest"),
                          runtime=g("runtime"), probe=g("probe"),
                          probe_manifest=g("probe_manifest"))


@dataclass(frozen=True)
class SimulatorBinding:
    binary: Optional[str]
    # where the binary came from: qemu_path, package, toolchains, default,
    # gem5_binary, FIM_GEM5_BINARY
    source: str
    gdb: Optional[str] = None
    # the toolchain profile's complaint, if one was consulted and is stale
    warning: Optional[str] = None


def _toolchain_profile(elf_path: Optional[str]) -> Mapping[str, Any]:
    if not elf_path or not os.path.isfile(str(elf_path)):
        return {}
    try:
        from fim.utils.elf_parser import detect_elf_arch
        return detect_elf_arch(str(elf_path))
    except Exception:
        return {}


def qemu_binding(config: Mapping[str, Any], elf_path: Optional[str] = None,
                 package=None) -> SimulatorBinding:
    """The QEMU (and GDB) this machine runs the campaign with. `package`
    is the resolved `simulator:` (or None)."""
    from fim.core.fim import DEFAULT_GDB, DEFAULT_QEMU
    stated_qemu, stated_gdb = config.get("qemu_path"), config.get("gdb_path")
    profile = _toolchain_profile(elf_path)
    # The profile's complaint matters only when it supplies a binary.
    warning = profile.get("error") if package is None and not (stated_qemu and stated_gdb) else None
    gdb = (stated_gdb or (package.gdb if package is not None and package.gdb else None)
           or (profile.get("gdb_path") if package is None else None) or DEFAULT_GDB)
    if stated_qemu:
        return SimulatorBinding(str(stated_qemu), "qemu_path", gdb, warning)
    if package is not None:
        arch = config.get("arch") or profile.get("name") or "riscv64"
        return SimulatorBinding(package.binary(arch), "package", gdb, warning)
    if profile.get("qemu_path"):
        return SimulatorBinding(str(profile["qemu_path"]), "toolchains", gdb, warning)
    return SimulatorBinding(DEFAULT_QEMU, "default", gdb, warning)


def qemu_cpus(package, arch: str) -> List[str]:
    """The CPU models the QEMU of `package` provides for `arch` on this
    machine: the list its manifest states (archs.<arch>.cpus), else what its
    binary answers to `-cpu help`, inside its image in the docker form. An
    install made before its manifest listed CPUs (hfim-sim-qemu 9.2.3 as its
    tag installs it) is still checked that way, with nothing reinstalled
    [] when neither can say, and then nothing is checked."""
    stated = package.cpus(arch)
    if stated:
        return stated
    try:
        binary = package.binary(arch)
    except Exception:
        return []
    image = package.image if package.form == "docker" else None
    return list(_cpus_answered(binary, image))


@functools.lru_cache(maxsize=None)
def _cpus_answered(binary: str, image: Optional[str]) -> Tuple[str, ...]:
    """What `<binary> -cpu help` lists, asked once per process. A docker
    image that is not here is not pulled to ask it."""
    try:
        if image:
            if subprocess.run(["docker", "image", "inspect", image],
                              capture_output=True).returncode != 0:
                return ()
            argv = ["docker", "run", "--rm", image, binary, "-cpu", "help"]
        else:
            argv = [binary, "-cpu", "help"]
        out = subprocess.run(argv, capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return ()
    # "Available CPUs:", then one indented model name per line (RISC-V and
    # Arm QEMU); a line that says more than a name is not read as one.
    return tuple(line.strip() for line in out.splitlines()
                 if line[:1].isspace() and len(line.split()) == 1)


def docker_image_id(image: str) -> Optional[str]:
    """The ID of the image a tag names on this machine now (docker image
    inspect), asked every time: a tag can be moved to another image while
    a process runs. None when the image is not here."""
    try:
        out = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    image_id = out.stdout.strip() if out.returncode == 0 else ""
    return image_id or None


@functools.lru_cache(maxsize=None)
def image_plugin_features(image_id: str, root: str) -> Optional[frozenset]:
    """The plugin_features of the manifest a docker image carries
    (<root>/manifest.yaml, copied in when the image is built), read once
    per image ID: an ID names one image's content, so the answer cannot go
    stale the way a tag's can (docker_image_id resolves the tag). A
    prebuilt image can predate the package checkout's manifest, so a
    feature the checkout lists may not be in the image's plugin. None when
    the image's manifest cannot be read."""
    import yaml
    try:
        out = subprocess.run(["docker", "run", "--rm", "--entrypoint", "cat", image_id,
                              f"{root.rstrip('/')}/manifest.yaml"],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    try:
        data = yaml.safe_load(out.stdout)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    features = data.get("plugin_features") or []
    if not isinstance(features, list):
        return None
    return frozenset(str(f) for f in features)


@dataclass(frozen=True)
class Gem5Machine:
    """How this machine runs a host gem5 binary when the campaign names no
    package: a docker image to run it in, the library path it needs, and the
    gem5 tree's stock configs (FIM_GEM5_IMAGE, FIM_GEM5_LD_PATH,
    FIM_GEM5_CONFIGS; Machine Binding hints, schema.VARIABLES)."""
    image: Optional[str]
    ld_path: str
    configs: Optional[str]


def gem5_machine(environ: Optional[Mapping[str, str]] = None) -> Gem5Machine:
    environ = os.environ if environ is None else environ
    return Gem5Machine(image=environ.get("FIM_GEM5_IMAGE") or None,
                       ld_path=environ.get("FIM_GEM5_LD_PATH", "") or "",
                       configs=environ.get("FIM_GEM5_CONFIGS") or None)


def gem5_binding(config: Mapping[str, Any], package=None, route: str = "classic",
                 environ: Optional[Mapping[str, str]] = None) -> SimulatorBinding:
    """The gem5 binary this machine runs the campaign with."""
    from fim.core.gem5_controller import DEFAULT_GEM5_BINARY, ENV_GEM5_BINARY
    environ = os.environ if environ is None else environ
    if package is not None:
        return SimulatorBinding(package.binary(route), "package")
    if config.get("gem5_binary"):
        return SimulatorBinding(str(config["gem5_binary"]), "gem5_binary")
    if environ.get(ENV_GEM5_BINARY):
        return SimulatorBinding(environ[ENV_GEM5_BINARY], ENV_GEM5_BINARY)
    return SimulatorBinding(DEFAULT_GEM5_BINARY, "default")


# ---------------------------------------------------------------------------
# Facts of this machine. Each is a declared variable
# (schema.VARIABLES) read here and nowhere else: where hfim keeps its state
# and packages, a package's install root, the Simulator Form override, the
# compiler override, a simulator package's env, the serial feeder's
# interpreter.
# ---------------------------------------------------------------------------

def hfim_home() -> "Path":
    """HFIM_HOME: where installed packages, stations and local state live.
    Needed before any campaign is resolved."""
    from pathlib import Path
    return Path(os.environ.get("HFIM_HOME", "~/.hfim")).expanduser()


def toolchains_file() -> Optional["Path"]:
    """The machine's private ELF toolchain profile, if its operator selected one."""
    from pathlib import Path
    path = os.environ.get("HFIM_TOOLCHAINS")
    return Path(path).expanduser() if path else None


def stated_native_root() -> Optional["Path"]:
    """HFIM_NATIVE_ROOT as this machine states it, or None."""
    from pathlib import Path
    stated = os.environ.get("HFIM_NATIVE_ROOT")
    return Path(stated).expanduser() if stated else None


def native_root() -> "Path":
    """HFIM_NATIVE_ROOT: where a native simulator install goes, one
    <name>/<version> directory per package. Default
    $HFIM_HOME/sim, so a Local Machine keeps everything it installs under
    HFIM_HOME; a Server states /opt/hfim/sim in its Machine Environment."""
    return stated_native_root() or hfim_home() / "sim"


def legacy_native_root() -> "Path":
    """Where an installation made before 1.14 put native installs: beside
    HFIM_HOME ($HFIM_HOME/../sim), which is ~/sim on a laptop. Installs
    there keep working; doctor and uninstall know it."""
    return hfim_home().parent / "sim"


def package_org() -> str:
    """HFIM_PACKAGE_ORG: the git organisation hfim, hfim-sdk and the
    simulator packages are installed from (a mirror, or a local directory of
    bare repositories). Default the HI-REST organisation on GitHub."""
    return (os.environ.get("HFIM_PACKAGE_ORG") or "https://github.com/HI-REST").rstrip("/")


def package_org_stated() -> bool:
    """Whether this machine names its own package organisation (a mirror).
    hfim itself then comes from that organisation's git repository too,
    not from PyPI."""
    return bool(os.environ.get("HFIM_PACKAGE_ORG"))


def simulator_form_override() -> Optional[str]:
    """HFIM_RUNTIME: the Simulator Form this machine asks for (docker or
    native). It enters the Records through the Simulator Install fingerprint."""
    return os.environ.get("HFIM_RUNTIME") or None


def host_variable(name: str) -> Optional[str]:
    """A variable a simulator package's manifest says the execution host
    sets (host.requires, host.licence_env): the host's own runtime and
    licence. Machine facts, never configuration; a licence value read here
    is passed to the simulator and never recorded."""
    return os.environ.get(str(name)) or None


def package_root(name: str, kind: str = "simulator") -> Optional[str]:
    """HFIM_SIM_<NAME> / HFIM_PROBE_<NAME>: a package's native install root."""
    from fim.core.simulator_manifest import _env_name
    return os.environ.get(_env_name(name, kind)) or None


def export_package_root(name: str, root: str) -> None:
    """Name a package's install root for the ${HFIM_SIM_<NAME>} paths of its
    manifest, unless this machine already names one."""
    from fim.core.simulator_manifest import _env_name
    os.environ.setdefault(_env_name(name), root)


def sdk_root() -> Optional[str]:
    """HFIM_SDK: an hfim-sdk checkout this machine points at."""
    return os.environ.get("HFIM_SDK") or None


def compiler_override(variable: str) -> Optional[str]:
    """RISCV_CC / AARCH64_CC: the cross compiler this machine names for an
    arch. The Build Record fingerprints what it points at."""
    return os.environ.get(variable) or None


def apply_package_env(env: Mapping[str, str]) -> None:
    """A native simulator package's declared env:, applied to this process so
    the simulator it starts inherits it. A value this machine already sets
    wins."""
    for key, value in env.items():
        os.environ.setdefault(key, value)


def feeder_venv() -> str:
    """FIM_USER_VENV: the virtualenv a serial feeder runs with."""
    return os.environ.get("FIM_USER_VENV", "")


def legacy_benchmark_roots() -> list:
    """Where a server installed before templates keeps benchmark sources:
    /opt/hfim/benchmarks, /srv/hfim, and $FIM_ROOT/benchmarks."""
    from pathlib import Path
    return [Path("/opt/hfim/benchmarks"), Path("/srv/hfim"),
            Path(os.environ.get("FIM_ROOT", "")) / "benchmarks"]


def default_binary(env_var: str, manifest_key: str, fallback: str) -> str:
    """The machine default for a QEMU-side binary: the variable naming it
    (FIM_QEMU_BINARY, FIM_GDB_BINARY), then the installed hfim-sim-qemu, then
    PATH."""
    import shutil
    from_env = os.environ.get(env_var)
    if from_env:
        return from_env
    try:
        from fim.core.simulator_manifest import find_manifest, load_manifest
        data = load_manifest(find_manifest("hfim-sim-qemu", None))
        # Prefer the form this machine is set up for: a native install root
        # if one is exported, otherwise the image.
        form = simulator_form_override() or (
            "native" if package_root("hfim-sim-qemu") else "docker")
        runtime = (data.get("runtime") or {}).get(form) or {}
        if manifest_key == "gdb":
            found = runtime.get("gdb")
        else:
            found = (runtime.get("binary") or {}).get("riscv64")
        if found:
            expanded = os.path.expandvars(found)
            # An unset ${HFIM_SIM_*} leaves the literal behind; that is not
            # a path, so fall through to PATH rather than hand it back.
            if "$" not in expanded:
                return expanded
    except Exception:
        pass
    return shutil.which(fallback) or fallback
