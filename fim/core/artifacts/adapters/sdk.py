# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ProgramInputs and ToolchainIdentity of a benchmark hfim-sdk compiles.

Program: the benchmark directory and the repository's startup/ (build.sh
links it before the SDK's own). Toolchain: the SDK version, the SDK files
build.sh compiles in or reads (build.sh, include/, src/), and the compiler
by the content of its binary, resolved the way build.sh
resolves it. The SDK's private .build_hash_<arch> is never read.

Build Invocation: the arguments and the environment the Build runs
build.sh with, derived once, here. From hfim-sdk 1.3 build.sh runs with
--settings-given: every Build Setting, the compiler the Toolchain
fingerprint found (--cc) and the boot layer the Program hashes (--startup)
are arguments, and build.sh reads neither fim.yaml nor OPTFLAG, RISCV_CC,
AARCH64_CC or HFIM_STARTUP. The Build Record names the
Build Settings arguments as its command; the compiler and the boot layer
enter it by content, as their own fingerprints.
"""
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..hashing import ContentHasher
from ..inputs import BuildRefused, InputFingerprint, LoadedCampaign
from ..records import ABSENT
from .config import sdk_target
from fim.core.configuration import schema as _schema

_COMPILERS = {
    # Debian and Ubuntu ship the cross compilers as *-linux-gnu-gcc
    # (gcc-riscv64-linux-gnu); a bare-metal build with -nostdlib runs on them.
    "riscv64": ("RISCV_CC", ("riscv64-unknown-elf-gcc", "riscv64-unknown-linux-gnu-gcc",
                             "riscv64-linux-gnu-gcc")),
    # Debian's linux-gnu gcc has no rv32i/ilp32 libgcc, which this build links.
    "riscv32": ("RISCV_CC", ("riscv64-unknown-elf-gcc", "riscv32-unknown-elf-gcc")),
    "aarch64": ("AARCH64_CC", ("aarch64-none-elf-gcc", "aarch64-linux-gnu-gcc")),
}


# The Build Settings and the build.sh option each one becomes. A campaign
# sets them, or a file it includes.
# Projected from the Key Schema (each Build Setting declares its option).
BUILD_SETTINGS: Mapping[str, str] = dict(_schema.BUILD_SETTINGS)


def _given(value: Any) -> bool:
    return value is not None and str(value).strip() != ""


def build_settings(lc: LoadedCampaign) -> Dict[str, str]:
    """The Build Settings of this campaign: each one from the campaign or a
    file it includes, else absent (build.sh then uses its own default). The
    optimisation level is written without a leading dash, the form build.sh
    expects (`O2`, not `-O2`)."""
    out: Dict[str, str] = {}
    for key in BUILD_SETTINGS:
        value = lc.config.get(key)
        if _given(value):
            text = str(value).strip()
            out[key] = text.lstrip("-") if key == "build_optflag" else text
    return out


# The first hfim-sdk whose build.sh takes --optflag, --runtime and
# --toolchain. An older one reads an unknown option as the benchmark path.
SETTINGS_SDK = (1, 2)
# The first whose build.sh takes --settings-given and --cc.
GIVEN_SDK = (1, 3)
# The first that keeps the git state beside the ELF and takes --git-dirty
# from a caller that can run git where the build cannot.
GIT_STATE_SDK = (1, 4)
# What build.sh 1.2 would read from the environment over its arguments, and
# 1.3 ignores under --settings-given. The Build runs without them: core
# passes what they would have said as arguments.
BUILD_ENVIRONMENT_OVERRIDES = ("OPTFLAG", "RISCV_CC", "AARCH64_CC", "HFIM_STARTUP")
_OPTFLAG_VARIABLE = next(v.name for v in _schema.VARIABLES if v.setting == "build_optflag")
# build.sh's own defaults, which --settings-given asks core to state.
DEFAULT_OPTFLAG = "O1"
DEFAULT_RUNTIME = "nostdlib"


def _version(text: Optional[str]) -> Tuple[int, ...]:
    parts = []
    for piece in str(text or "").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


@dataclass(frozen=True)
class BuildInvocation:
    """The Build View: everything build.sh is started
    with, derived once from the resolved configuration and the SDK that
    runs it. `legacy_sdk` is an SDK older than the Build Settings options,
    which reads the benchmark's fim.yaml itself and gets none of them."""
    arch: str
    target: str
    settings: Tuple[Tuple[str, str], ...]
    legacy_sdk: bool = False
    # hfim-sdk 1.3 or later: build.sh runs with --settings-given.
    given: bool = False
    # The compiler the Toolchain fingerprint found, and the boot layer.
    cc: Optional[str] = None
    # The simulator image `cc` lives in, when the pinned package declares
    # the compiler and runs in the docker form: the Build runs there.
    image: Optional[str] = None
    # Whether the repository has uncommitted changes, as git on this machine
    # sees it; the image the Build runs in has no git. Not in the Record.
    git_dirty: Optional[bool] = None
    startup: Optional[str] = None
    # OPTFLAG from the environment, when no file states build_optflag (an
    # Operator Override). It reaches build.sh as
    # --optflag, never through the environment.
    optflag_override: Optional[str] = None

    @property
    def recorded_arguments(self) -> List[str]:
        """The command the Build Record names: the arch, the target and the
        Build Settings the campaign or the benchmark states."""
        args = ["--arch", self.arch, "--target", self.target]
        if not self.legacy_sdk:
            for key, value in self.settings:
                args += [BUILD_SETTINGS[key], value]
        return args

    @property
    def arguments(self) -> List[str]:
        """The arguments after the benchmark path, as build.sh is run."""
        if self.legacy_sdk:
            return ["--arch", self.arch, "--target", self.target]
        stated = dict(self.settings)
        if self.optflag_override and "build_optflag" not in stated:
            stated["build_optflag"] = self.optflag_override
        if not self.given:
            args = ["--arch", self.arch, "--target", self.target]
            for key, value in stated.items():
                args += [BUILD_SETTINGS[key], value]
            if self.startup:
                args += ["--startup", self.startup]
            return args
        args = ["--arch", self.arch, "--target", self.target, "--settings-given",
                "--optflag", stated.get("build_optflag", DEFAULT_OPTFLAG),
                "--runtime", stated.get("build_runtime", DEFAULT_RUNTIME)]
        if self.cc:
            args += ["--cc", self.cc]
        elif stated.get("build_toolchain"):
            args += ["--toolchain", stated["build_toolchain"]]
        if self.startup:
            args += ["--startup", self.startup]
        if self.git_dirty is not None:
            args += ["--git-dirty", "true" if self.git_dirty else "false"]
        return args

    def environment(self, base: Optional[Mapping[str, str]] = None) -> Optional[Dict[str, str]]:
        """The environment build.sh runs in: this process's, without the
        variables build.sh would read over its arguments. An SDK older
        than 1.3 still takes the compiler from RISCV_CC / AARCH64_CC, so
        it gets the one the Record fingerprints there. None: inherit."""
        if self.legacy_sdk:
            return None
        env = {k: v for k, v in (os.environ if base is None else base).items()
               if k not in BUILD_ENVIRONMENT_OVERRIDES}
        if not self.given and self.cc:
            env[_COMPILERS.get(self.arch, _COMPILERS["riscv64"])[0]] = self.cc
        return env


def build_invocation(lc: LoadedCampaign, sdk: Optional[Path] = None,
                     environment=None) -> BuildInvocation:
    """The Build View of a campaign. `sdk` is the checkout that will run
    it; a setting only the campaign states cannot reach the compiler of an
    SDK that predates the options, and the Build is refused instead."""
    check_startup(lc)
    settings = build_settings(lc)
    legacy = given = False
    version = None
    if sdk is not None:
        from fim.core.simulator_manifest import _sdk_version
        version = _sdk_version(sdk / "manifest.yaml")
        given = _version(version) >= GIVEN_SDK
    if settings and sdk is not None:
        if _version(version) < SETTINGS_SDK:
            stated = sorted(k for k in settings if _given(lc.config.get(k)))
            if stated:
                raise BuildRefused(
                    f"the campaign sets {', '.join(stated)}, which needs hfim-sdk "
                    f"{'.'.join(map(str, SETTINGS_SDK))} or later to reach the compiler; "
                    f"the SDK at {sdk} is {version or 'unversioned'}. Update it "
                    f"(hfim sdk install).")
            legacy = True
    if sdk is not None and _version(version) < SETTINGS_SDK:
        legacy = True
    arch = str(lc.campaign.arch or "riscv64")
    target = sdk_target(lc)
    compiler = build_compiler(lc, sdk, arch)
    startup = str(startup_dir(lc.root, arch)) if target == "qemu-bare" else None
    # OPTFLAG is read the way the Build Record reads it, through the
    # Environment port; the Resolver already refused it if a file states a
    # different build_optflag.
    from ..inputs import ProcessEnvironment
    override = ((environment or ProcessEnvironment()).get(_OPTFLAG_VARIABLE) or "")
    override = override.strip().lstrip("-") or None
    git_dirty = _repository_dirty(lc.root) if _version(version) >= GIT_STATE_SDK else None
    return BuildInvocation(arch=arch, target=target, settings=tuple(settings.items()),
                           legacy_sdk=legacy, given=given and not legacy,
                           cc=compiler.path if compiler else None,
                           image=compiler.image if compiler else None, startup=startup,
                           optflag_override=override, git_dirty=git_dirty)


def template_invocation(pins, benchmark: str, sdk: Path) -> Optional[BuildInvocation]:
    """The Build View of `hfim build <benchmark dir>`, which names no
    campaign: the boot layer's or the board's arch, and the build target,
    the compiler and the image of the simulator package hfim.yaml pins, as
    a campaign of the template that sets no build_* gets them. None when
    the template pins no package or it is not installed here."""
    from fim.core.configuration.sources import read_yaml
    from fim.core.simulator_manifest import (SimulatorManifestError, find_manifest,
                                             load_manifest, parse_package_ref)
    if not pins.simulator:
        return None
    try:
        manifest = load_manifest(find_manifest(*parse_package_ref(pins.simulator)))
    except SimulatorManifestError:
        return None
    target = (manifest.get("sdk") or {}).get("build_target")
    config = {"benchmark": benchmark, "simulator": pins.simulator, "arch": pins.arch,
              "simulator_backend": "gem5" if target == "gem5-se" else None}
    return build_invocation(LoadedCampaign(path=pins.path, root=pins.root, benchmark=benchmark,
                                           config=config, template=read_yaml(str(pins.path)) or {}),
                            sdk)


def missing_compiler(pins, sdk: Optional[Path]) -> Optional[str]:
    """Why no benchmark of this template can be compiled here, with what
    installs the compiler; None when a compiler is found, or the pinned
    package declares its own."""
    from fim.core.simulator_manifest import (SimulatorManifestError, find_manifest,
                                             load_manifest, parse_package_ref)
    arch = pins.arch
    if pins.simulator:
        try:
            manifest = load_manifest(find_manifest(*parse_package_ref(pins.simulator)))
        except SimulatorManifestError:
            return None     # reported as not installed; it may bring the compiler
        if ((manifest.get("sdk") or {}).get("toolchains") or {}).get(arch):
            return None
    if find_compiler(sdk, arch, None) is not None:
        return None
    var, names = _COMPILERS.get(arch, _COMPILERS["riscv64"])
    package = {"aarch64": "gcc-aarch64-linux-gnu"}.get(arch, "gcc-riscv64-unknown-elf")
    return (f"no {arch} compiler on PATH ({', '.join(names)}) and the simulator package "
            f"brings none; on Debian and Ubuntu: sudo apt install {package}; elsewhere, "
            f"set {var} to one")


def _repository_dirty(root: Path) -> Optional[bool]:
    """Whether the repository at `root` has uncommitted changes, or None
    when it is not a git repository or git cannot run here."""
    import subprocess
    try:
        done = subprocess.run(["git", "-C", str(root), "status", "--porcelain"],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return bool(done.stdout.strip()) if done.returncode == 0 else None


def build_arguments(lc: LoadedCampaign, sdk: Optional[Path] = None) -> List[str]:
    """The arguments `hfim run` gives build.sh after the benchmark path."""
    return build_invocation(lc, sdk).arguments


def startup_dir(root: Path, arch: str) -> Path:
    """The boot layer build.sh links for a qemu-bare build, by its own rule
    (_find_startup): startup/<arch>, else startup/ when it holds start.S."""
    per_arch = root / "startup" / arch
    if per_arch.is_dir():
        return per_arch
    if (root / "startup" / "start.S").is_file():
        return root / "startup"
    return per_arch


def check_startup(lc: LoadedCampaign) -> None:
    """hfim.yaml's `startup:` block names the boot layer the template
    ships. build.sh finds that layer by its own rule and links start.S and
    link.ld from it, so a block naming anything else would describe a
    build that does not happen: the Build is refused. Checked for the arch
    the block declares, on the target that links a boot layer."""
    block = lc.template.get("startup")
    if not isinstance(block, Mapping) or sdk_target(lc) != "qemu-bare":
        return
    arch = str(lc.campaign.arch or "riscv64")
    if str(block.get("arch") or arch) != arch:
        return
    used = startup_dir(lc.root, arch)
    expected = {"dir": used, "start": used / "start.S", "linker": used / "link.ld"}
    for key, path in expected.items():
        named = block.get(key)
        if named and (lc.root / str(named)).resolve() != path.resolve():
            raise BuildRefused(
                f"hfim.yaml startup.{key} is {named}, but build.sh links "
                f"{path.relative_to(lc.root)} for {arch}: the SDK finds the boot layer at "
                f"startup/<arch>/ (start.S, link.ld). Move the files there, or correct "
                f"hfim.yaml.")
    target = block.get("build_target")
    if target and str(target) != "qemu-bare":
        raise BuildRefused(
            f"hfim.yaml startup.build_target is {target}, but the boot layer is linked "
            f"only by a qemu-bare build.")


def _find_sdk(lc: LoadedCampaign) -> Optional[Path]:
    # Inside the range the template pins: the SDK the build runs.
    from fim.core.simulator_manifest import find_template_sdk
    return find_template_sdk(lc.root)


class SdkProgram:
    def __init__(self, sdk_locator=None, environment=None):
        self._locate = sdk_locator or _find_sdk
        self._environment = environment

    def benchmark_source(self, lc: LoadedCampaign) -> Sequence[Path]:
        d = lc.root / "benchmarks" / lc.benchmark
        return [d] if d.exists() else []

    def shared_source(self, lc: LoadedCampaign) -> Sequence[Path]:
        startup = lc.root / "startup"
        return [startup] if startup.exists() else []

    def build_target(self, lc: LoadedCampaign) -> str:
        return f"{lc.campaign.arch or 'riscv64'}-{sdk_target(lc)}"

    def build_invocation(self, lc: LoadedCampaign) -> BuildInvocation:
        return build_invocation(lc, self._locate(lc), self._environment)

    def build_arguments(self, lc: LoadedCampaign) -> Sequence[str]:
        return self.build_invocation(lc).arguments

    def build_environment(self, lc: LoadedCampaign) -> Optional[Dict[str, str]]:
        return self.build_invocation(lc).environment()

    def build_image(self, lc: LoadedCampaign) -> Optional[str]:
        return self.build_invocation(lc).image

    def build_command(self, lc: LoadedCampaign) -> Optional[str]:
        return " ".join(["hfim-sdk build.sh", *self.build_invocation(lc).recorded_arguments])


def find_compiler(sdk: Optional[Path], arch: str, toolchain: Optional[str]) -> Optional[Path]:
    """build.sh's lookup, in its order: RISCV_CC / AARCH64_CC (the
    operator's override), then the build_toolchain named under
    sdk/toolchains/ or on PATH, then the usual names on PATH. These are
    locations: what they point at is the Input, by content."""
    var, names = _COMPILERS.get(arch, _COMPILERS["riscv64"])
    from fim.core.machine_binding import compiler_override
    explicit = compiler_override(var)
    if explicit:
        found = shutil.which(explicit)
        return Path(found).resolve() if found else None
    if toolchain:
        cand = sdk / "toolchains" / toolchain if sdk is not None else None
        if cand is not None and cand.exists() and not cand.is_dir():
            return cand.resolve()
        if cand is not None and cand.is_dir():
            hits = sorted((cand / "bin").glob("*-gcc"))
            if hits:
                return hits[0].resolve()
        found = shutil.which(toolchain)
        return Path(found).resolve() if found else None
    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


@dataclass(frozen=True)
class Compiler:
    """The compiler a Build runs. With `image`, `path` is a command inside
    that simulator image and the Build runs there; without, a path on this
    machine."""
    path: str
    image: Optional[str] = None


def _package_compiler(lc: LoadedCampaign, arch: str) -> Optional[Compiler]:
    """The compiler the pinned simulator package declares for `arch` (its
    manifest's sdk.toolchains), or None when the campaign pins no package
    or the package declares none. The compiler is for the build target the
    package declares (sdk.build_target: qemu-bare, or gem5-se for a static
    Linux ELF), so it builds only that target. A package that declares one
    it cannot provide refuses the Build rather than handing it to another
    compiler."""
    if not lc.campaign.simulator:
        return None
    from fim import __version__ as core_version
    from fim.core.simulator_manifest import SimulatorManifestError, resolve_simulator
    try:
        sim = resolve_simulator(lc.config, core_version)
    except SimulatorManifestError:
        return None  # the Simulator Install refuses it, with the reason
    block = (sim.sdk or {}) if sim else {}
    name = (block.get("toolchains") or {}).get(arch)
    if not name or block.get("build_target") not in (None, sdk_target(lc)):
        return None
    if sim.form == "docker":
        return Compiler(str(name), sim.image)
    found = shutil.which(str(name), path=str(Path(sim.root) / "bin")) or shutil.which(str(name))
    if not found:
        raise BuildRefused(
            f"{sim.name}@{sim.version} builds {arch} benchmarks with {name}, which is "
            f"neither in {Path(sim.root) / 'bin'} nor on PATH. Install the package's "
            f"toolchain, or set {_COMPILERS.get(arch, _COMPILERS['riscv64'])[0]} to a compiler.")
    return Compiler(str(Path(found).resolve()))


def build_compiler(lc: LoadedCampaign, sdk: Optional[Path],
                   arch: Optional[str] = None) -> Optional[Compiler]:
    """The compiler of this campaign's Build, in order: the operator's
    RISCV_CC / AARCH64_CC, the campaign's build_toolchain, the compiler the
    pinned simulator package declares, then the usual names on this
    machine. The host lookup alone would make one campaign compile with
    a different compiler on each machine."""
    arch = arch or str(lc.campaign.arch or "riscv64")
    var = _COMPILERS.get(arch, _COMPILERS["riscv64"])[0]
    from fim.core.machine_binding import compiler_override
    toolchain = build_settings(lc).get("build_toolchain")
    if not compiler_override(var) and not toolchain:
        package = _package_compiler(lc, arch)
        if package is not None:
            return package
    cc = find_compiler(sdk, arch, toolchain)
    return Compiler(str(cc)) if cc else None


class SdkToolchain:
    def __init__(self, hasher: ContentHasher, sdk_locator=None):
        self.hasher = hasher
        self._locate = sdk_locator

    def sdk(self, lc: LoadedCampaign) -> Optional[Path]:
        return (self._locate or _find_sdk)(lc)

    def fingerprints(self, lc: LoadedCampaign) -> Sequence[InputFingerprint]:
        sdk = self.sdk(lc)
        fps: List[InputFingerprint] = []
        if sdk is None:
            fps.append(InputFingerprint("toolchain", "sdk", ABSENT))
        else:
            from fim.core.simulator_manifest import _sdk_version
            version = _sdk_version(sdk / "manifest.yaml")
            fps.append(InputFingerprint("toolchain", "sdk_version", str(version or ABSENT)))
            if _version(version) < SETTINGS_SDK:
                # build.sh takes no Build Setting as an argument and reads
                # fim.yaml and the environment itself: the Record cannot
                # vouch for the settings it compiled with.
                fps.append(InputFingerprint("toolchain", "build_mode", "legacy-sdk"))
            files = {"build.sh": (sdk / "build.sh", None)}
            for sub in ("include", "src"):
                files.update(self.hasher.hash_tree(sdk / sub, sdk))
            for rel, value in sorted(files.items()):
                path = value[0]
                digest = value[1] or self.hasher.hash_file(path)
                fps.append(InputFingerprint("toolchain", f"sdk/{rel}", digest))
        compiler = build_compiler(lc, sdk)
        if compiler is None:
            value = ABSENT
        elif compiler.image:
            # A compiler inside an image is identified by the image, which
            # changes whenever it is rebuilt, and its name in it.
            from .simulator import docker_image_id
            value = f"image:{docker_image_id(compiler.image) or 'unresolved'}:{compiler.path}"
        else:
            value = self.hasher.hash_file(Path(compiler.path))
        fps.append(InputFingerprint("toolchain", "compiler", value))
        return fps
