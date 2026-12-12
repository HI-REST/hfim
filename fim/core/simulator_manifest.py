# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Simulator manifests: how hfim finds and uses a packaged simulator.

A campaign names its simulator as ``simulator: gem5@23.0.1`` (the short
name; ``hfim-sim-gem5@23.0.1``, the full one, means the same). The
package (a separate repository, e.g. HI-REST/hfim-sim-gem5) ships a
``manifest.yaml`` describing what it provides and how to run it in two
forms: ``docker`` (an image with the binaries inside, for laptops) and
``native`` (an in-place install, the server). Core resolves the reference
to a manifest, checks the manifest's ``core`` range against its own
version, picks the form from ``HFIM_RUNTIME`` and hands the campaign
concrete binary and config-script paths. This replaces the environment
variable trio (FIM_GEM5_BINARY, FIM_GEM5_IMAGE, FIM_GEM5_LD_PATH) and the
hard-coded config-script paths.

Where manifests are looked up, in order:
  1. ``simulator_manifest: <path>`` in the campaign config (explicit).
  2. ``$HFIM_SIM_<NAME>`` (e.g. HFIM_SIM_GEM5): a native install root that
     contains ``manifest.yaml``.
  3. ``$HFIM_HOME/simulators/<name>/<version>/manifest.yaml`` (default
     ``~/.hfim``), the local registry ``hfim sim install`` populates.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml


class SimulatorManifestError(RuntimeError):
    """A simulator reference could not be resolved or is incompatible."""


_REF_RE = re.compile(r"^(?P<name>[a-z0-9][a-z0-9._-]*)(?:@(?P<version>[0-9][0-9A-Za-z.+-]*))?$")

# The repository prefix of each package kind. The command (or the key:
# `simulator:`, `probe:`) already says the kind, so a reference may leave
# it out: `ovp` is `hfim-sim-ovp`, `openocd` is `hfim-probe-openocd`.
KIND_PREFIX = {"simulator": "hfim-sim-", "probe": "hfim-probe-", "template": "hfim-template-"}

NAMESPACE_REFUSAL = (
    "owner/ and github: names come in a later release; for now use --path <checkout> "
    "or HFIM_PACKAGE_ORG")


def parse_ref(ref: str, kind: str = "simulator") -> Tuple[str, Optional[str]]:
    """``hfim-sim-gem5@23.0.1`` -> ("hfim-sim-gem5", "23.0.1"), as written.
    A reference that names an owner or a source (``acme/ovp``,
    ``github:acme/sim``) is refused with what to do instead."""
    text = str(ref).strip()
    if "/" in text or ":" in text:
        raise SimulatorManifestError(f"{kind} reference {ref!r}: {NAMESPACE_REFUSAL}")
    m = _REF_RE.match(text)
    if not m:
        raise SimulatorManifestError(
            f"{kind} reference {ref!r} is not <name>[@<version>]")
    return m.group("name"), m.group("version")


def canonical_name(kind: str, name: str) -> str:
    """The full package name of `name` for a package `kind`: lower case,
    with the kind's prefix when it has none (``ovp`` -> ``hfim-sim-ovp``).
    A name that already starts with ``hfim-`` is the full name and stays as
    it is, so every pin written before short names means what it meant."""
    text = str(name).strip().lower()
    if not text or text.startswith("hfim-"):
        return text
    if kind == "sdk":
        return "hfim-sdk" if text == "sdk" else text
    return KIND_PREFIX.get(kind, "") + text


def _installed_as(kind: str, name: str) -> bool:
    """Whether a package of `kind` is on this machine under exactly `name`:
    a registry entry, or a native root (HFIM_SIM_<NAME>) whose manifest
    names it."""
    if kind not in ("simulator", "probe"):
        return False
    reg = _machine().hfim_home() / (kind + "s") / name
    if reg.is_dir() and any((d / "manifest.yaml").is_file() for d in reg.iterdir()):
        return True
    root = _machine().package_root(name, kind)
    if root:
        try:
            data = read_package_file(Path(root).expanduser() / "manifest.yaml") or {}
        except (OSError, yaml.YAMLError):
            return False
        return isinstance(data, dict) and data.get("name") == name
    return False


def parse_package_ref(ref: str, kind: str = "simulator") -> Tuple[str, Optional[str]]:
    """A package reference of `kind` as (full name, version or None):
    ``ovp@0.6.9`` and ``hfim-sim-ovp@0.6.9`` are both ("hfim-sim-ovp",
    "0.6.9"); ``qemu`` is ("hfim-sim-qemu", None). Every place that reads a
    `simulator:` or `probe:` pin, or a name given to `hfim sim|probe
    install`, resolves it here.

    A package registered under a name without the prefix (built from a
    checkout whose manifest says `name: acme-emu`) was pinned by that name
    before short names existed; when it is installed and the prefixed name
    is not, the name stays as written, so the pin resolves as it did."""
    text = str(ref).strip()
    head, at, tail = text.partition("@")
    name, version = parse_ref(head.lower() + at + tail, kind)
    full = canonical_name(kind, name)
    if full != name and _installed_as(kind, name) and not _installed_as(kind, full):
        return name, version
    return full, version


def canonical_ref(ref: Optional[str], kind: str = "simulator") -> Optional[str]:
    """`ref` written with its full name (``gem5@23.1.0`` ->
    ``hfim-sim-gem5@23.1.0``), for comparing two pins; `ref` as given when
    it is empty or does not parse."""
    if not ref:
        return ref
    try:
        name, version = parse_package_ref(ref, kind)
    except SimulatorManifestError:
        return ref
    return f"{name}@{version}" if version else name


def package_protocol(data: Optional[Dict], backend: str) -> int:
    """The driver protocol a package's manifest declares for `backend`:
    ``protocol: 5`` (one protocol for the package) or ``protocol: {ovp: 5}``
    (one per backend). 1 when it declares none."""
    value = (data or {}).get("protocol")
    if isinstance(value, dict):
        value = value.get(backend)
    try:
        return int(value or 1)
    except (TypeError, ValueError):
        raise SimulatorManifestError(
            f"manifest protocol {value!r} for {backend} is not a number") from None


def _vtuple(v: str) -> Tuple[int, ...]:
    parts = re.split(r"[.+-]", v)
    out: List[int] = []
    for p in parts:
        m = re.match(r"^\d+", p)
        if not m:
            break
        out.append(int(m.group(0)))
    return tuple(out) or (0,)


def _cmp(a: Tuple[int, ...], b: Tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    a2 = a + (0,) * (n - len(a))
    b2 = b + (0,) * (n - len(b))
    return (a2 > b2) - (a2 < b2)


def core_in_range(range_spec: str, core_version: str) -> bool:
    """Evaluate a comma-separated list of comparators (``>=1.1,<2``)."""
    cv = _vtuple(core_version)
    for clause in str(range_spec).split(","):
        clause = clause.strip()
        if not clause:
            continue
        m = re.match(r"^(>=|<=|==|>|<|!=)?\s*([0-9][0-9A-Za-z.+-]*)$", clause)
        if not m:
            raise SimulatorManifestError(f"bad core range clause {clause!r}")
        op, ver = m.group(1) or "==", _vtuple(m.group(2))
        c = _cmp(cv, ver)
        ok = {
            ">=": c >= 0, "<=": c <= 0, "==": c == 0,
            ">": c > 0, "<": c < 0, "!=": c != 0,
        }[op]
        if not ok:
            return False
    return True


def highest_in_range(versions, range_spec: Optional[str]) -> Optional[str]:
    """The highest of `versions` inside `range_spec` (any version when it
    is empty), or None. How an install picks a tag."""
    inside = [v for v in versions if not range_spec or core_in_range(range_spec, v)]
    return max(inside, key=_vtuple) if inside else None


def install_command(name: str, version: Optional[str] = None) -> str:
    """The command that installs a simulator package, at `version` when one
    is pinned. find_manifest's hint, doctor's pin line and `hfim setup` all
    print it from here, so the three can never name different commands."""
    return f"hfim sim install {name}{'@' + version if version else ''}"


def sdk_range(pin: Optional[str]) -> str:
    """The version range of a template's `sdk:` pin. Written like `core:`,
    `hfim-sdk>=1.3,<2`; the older `hfim-sdk@1.0` keeps meaning "1.0 or
    newer", so no repository changes meaning. "" for no pin, or the bare
    name (any version)."""
    text = str(pin or "").strip()
    name = text.split("@", 1)[0] if "@" in text else re.split(r"[<>=!]", text, maxsplit=1)[0]
    rest = text[len(name):].strip()
    if rest.startswith("@"):
        return f">={rest[1:].strip()}" if rest[1:].strip() else ""
    return rest


def sdk_install_command(pin: Optional[str] = None) -> str:
    """The command that installs an hfim-sdk inside a template's pin. The
    range is quoted: `<` and `>` mean redirection to a shell."""
    rng = sdk_range(pin)
    return f"hfim sdk install 'hfim-sdk{rng}'" if rng else "hfim sdk install"


# -- prebuilt images --------------------------------------------------------
# A docker-form package can name, under runtime.docker.prebuilt, an image a
# maintainer built and pushed to a registry, so an install downloads it
# instead of building it. The reference is pinned by digest: a tag can be
# moved, a digest names one image. Either the reference alone,
#
#     prebuilt: ghcr.io/hi-rest/hfim-sim-gem5@sha256:<64 hex>
#
# or the reference and the platforms of the hosts that use it, as Docker
# names a host (`docker version`: Server.Os/Server.Arch):
#
#     prebuilt:
#       ref: ghcr.io/hi-rest/hfim-sim-gem5@sha256:<64 hex>
#       platforms: [linux/amd64, linux/arm64]
#
# A host whose platform is not listed builds the image instead; no list
# means every host. The list names hosts, not the image's own platform: an
# image that is linux/amd64 on every host (an arm64 Mac runs it emulated,
# as it runs the image a build there makes) lists both.

# The registry entry of a package installed from its prebuilt image holds
# this file, naming the reference it was pulled by.
PREBUILT_FILE = ".hfim-prebuilt"

_PREBUILT_RE = re.compile(
    r"^(?P<repository>[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]+)?"
    r"(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)+)"
    r"@(?P<digest>sha256:[0-9a-f]{64})$")
_PLATFORM_RE = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?$")


@dataclass(frozen=True)
class PrebuiltImage:
    """runtime.docker.prebuilt of a manifest: where its image can be
    downloaded from, and the host platforms that use it (empty: any)."""
    ref: str                        # <repository>@sha256:<hex>
    repository: str
    digest: str                     # sha256:<hex>
    platforms: Tuple[str, ...] = ()

    def serves(self, platform: str) -> bool:
        return not self.platforms or platform in self.platforms


def prebuilt_image(data: Optional[Dict]) -> Optional[PrebuiltImage]:
    """The prebuilt image a manifest declares, None when it declares none.
    Raises SimulatorManifestError when the key is there but is not a
    reference pinned by digest, or its platform list is malformed."""
    data = data or {}
    docker = (data.get("runtime") or {}).get("docker") or {}
    value = docker.get("prebuilt") if isinstance(docker, dict) else None
    if value in (None, ""):
        return None
    platforms: Any = ()
    if isinstance(value, dict):
        ref, platforms = value.get("ref"), value.get("platforms") or ()
    else:
        ref = value
    m = _PREBUILT_RE.match(str(ref or "").strip())
    if not m:
        raise SimulatorManifestError(
            f"runtime.docker.prebuilt {ref!r} is not an image reference pinned by "
            f"digest (<registry>/<repository>@sha256:<64 hex digits>)")
    if isinstance(platforms, str) or not all(
            isinstance(p, str) and _PLATFORM_RE.match(p) for p in platforms):
        raise SimulatorManifestError(
            f"runtime.docker.prebuilt.platforms {platforms!r} is not a list of "
            f"platforms such as linux/amd64")
    return PrebuiltImage(ref=m.group(0), repository=m.group("repository"),
                         digest=m.group("digest"), platforms=tuple(platforms))


def prebuilt_of(entry: Path) -> Optional[str]:
    """The reference a registry entry's image was pulled by, None when the
    image was built on this machine."""
    marker = Path(entry) / PREBUILT_FILE
    if not marker.is_file():
        return None
    try:
        return marker.read_text().strip() or None
    except OSError:
        return None


def _subst(value, root: str) -> str:
    """Expand ``${root}`` and ``${HFIM_SIM_*}``-style variables."""
    s = str(value).replace("${root}", root)
    return os.path.expandvars(s)


@dataclass
class ResolvedSimulator:
    name: str
    version: str
    form: str                      # "docker" | "native"
    root: str                      # in-image root (docker) or install root (native)
    image: Optional[str]           # docker image, docker form only
    binaries: Dict[str, str]       # backend/arch -> path (in-image for docker)
    configs: Dict[str, str]        # key -> path (in-image for docker)
    env: Dict[str, str]
    backends: List[str]
    sdk: Dict
    boards: List[str]
    firmware: List[str]
    gdb: Optional[str] = None
    archs: Dict[str, Dict] = field(default_factory=dict)
    plugins: Dict[str, str] = field(default_factory=dict)
    # One line saying what the package is, printed wherever hfim names it.
    description: str = ""
    manifest_path: Optional[str] = None
    raw: Dict = field(default_factory=dict)
    # The registry reference (pinned by digest) the docker image was
    # downloaded by, None when it was built on this machine.
    prebuilt: Optional[str] = None

    def drives(self, backend: str) -> bool:
        """Whether this package runs `backend` campaigns, by its manifest's
        `backends:`, never by its name: hfim-sim-qemu-xuantie is a QEMU
        package whose name does not end in "qemu", and reading the name
        sent its campaigns to toolchains.json's QEMU without a word."""
        return backend in self.backends

    def cpus(self, arch: str) -> List[str]:
        """The CPU models this package was built and checked with for `arch`
        (its manifest's archs.<arch>.cpus), or [] when it does not say."""
        return [str(c) for c in ((self.archs.get(arch) or {}).get("cpus") or [])]

    def binary(self, key: str) -> str:
        try:
            return self.binaries[key]
        except KeyError:
            raise SimulatorManifestError(
                f"{self.name}@{self.version} provides no binary for {key!r} "
                f"(has {sorted(self.binaries)})") from None

    def config(self, key: str) -> str:
        try:
            return self.configs[key]
        except KeyError:
            raise SimulatorManifestError(
                f"{self.name}@{self.version} ships no config script {key!r} "
                f"(has {sorted(self.configs)})") from None


def _machine():
    """This machine's facts (fim.core.machine_binding)."""
    from fim.core import machine_binding
    return machine_binding


def _env_name(name: str, kind: str = "simulator") -> str:
    if kind == "probe":
        return "HFIM_PROBE_" + re.sub(r"[^A-Z0-9]", "_", name.upper().removeprefix("HFIM-PROBE-"))
    return "HFIM_SIM_" + re.sub(r"[^A-Z0-9]", "_", name.upper().removeprefix("HFIM-SIM-"))


def find_manifest(name: str, version: Optional[str],
                  explicit: Optional[str] = None, kind: str = "simulator") -> Path:
    """The manifest of a package: a simulator, or a probe."""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_dir():
            p = p / "manifest.yaml"
        if not p.is_file():
            raise SimulatorManifestError(f"{kind}_manifest {explicit!r} not found")
        return p
    try:
        name = parse_package_ref(name, kind)[0]
    except SimulatorManifestError:
        name = canonical_name(kind, name)
    env = _env_name(name, kind)
    root = _machine().package_root(name, kind)
    if root:
        p = Path(root).expanduser() / "manifest.yaml"
        if p.is_file():
            return p
        raise SimulatorManifestError(
            f"{env}={root!r} has no manifest.yaml")
    home = _machine().hfim_home()
    reg = home / (kind + "s") / name
    if version:
        p = reg / version / "manifest.yaml"
        if p.is_file():
            return p
    elif reg.is_dir():
        versions = sorted((d for d in reg.iterdir() if (d / "manifest.yaml").is_file()),
                          key=lambda d: _vtuple(d.name), reverse=True)
        if versions:
            return versions[0] / "manifest.yaml"
    have = sorted((d.name for d in reg.iterdir() if (d / "manifest.yaml").is_file()),
                  key=_vtuple) if reg.is_dir() else []
    if kind != "simulator":
        hint = (f"Installed: {', '.join(name + '@' + v for v in have)}." if have
                else f"Put the package in {reg / '<version>'}, or set {env}.")
    else:
        # The last thing said is the command that installs what is missing:
        # the pinned version, not whatever is newest.
        hint = (f"Installed: {', '.join(name + '@' + v for v in have)}. " if have
                else f"{env} can name a native install instead. ")
        hint += f"Install it with `{install_command(name, version)}`."
    raise SimulatorManifestError(
        f"{kind} {name}{'@' + version if version else ''} not installed: "
        f"looked at {kind}_manifest, {env}, and {reg}. {hint}")


def read_package_file(path) -> Any:
    """A package's manifest.yaml (a simulator, probe or the SDK) as
    written, without the simulator schema check. These are the installed
    packages' own files, not configuration (this is the one module that
    reads them). Raises OSError or yaml.YAMLError."""
    with open(path) as fh:
        return yaml.safe_load(fh)


def host_runtime_status(data: Dict) -> List[str]:
    """What a package's `host:` section needs from this machine, and whether
    it has it: the runtime variables, a licence variable (named, never its
    value) and the runtime files. [] for a package without the section."""
    host = (data or {}).get("host") or {}
    if not isinstance(host, dict) or not host:
        return []
    from fim.core.machine_binding import host_variable
    lines = []
    missing = [str(v) for v in host.get("requires") or [] if not host_variable(v)]
    lines.append("host runtime: " + (f"missing ({', '.join(missing)} not set)" if missing
                                     else "found"))
    licence = [str(v) for v in host.get("licence_env") or []]
    if licence:
        have = next((v for v in licence if host_variable(v)), None)
        lines.append(f"host licence: from {have}" if have else
                     f"host licence: unresolved (set one of {', '.join(licence)} "
                     f"on the host that runs the campaign)")
    absent = []
    for key, value in (host.get("files") or {}).items():
        p = os.path.expandvars(str(value))
        if "${" in p or not os.path.isfile(p):
            absent.append(str(key))
    if host.get("files"):
        lines.append("host files: " + (f"missing {', '.join(absent)}" if absent else "found"))
    return lines


def load_manifest(path: Path) -> Dict:
    data = read_package_file(path) or {}
    for key in ("name", "version", "core", "runtime"):
        if key not in data:
            raise SimulatorManifestError(f"{path}: manifest lacks {key!r}")
    return data


# The order the Simulator Form is chosen in. `hfim doctor` reports it
# from the same function, so the two can never disagree.
# HFIM_RUNTIME, an Operator Override of a Machine Binding hint, wins over the
# campaign's runtime: key (the more specific source).
FORM_PRECEDENCE = (
    "the caller", "HFIM_RUNTIME", "the campaign's runtime: key",
    "the package's runtime_default", "the only form the package ships",
    "an exported native root (HFIM_SIM_<NAME>)", "docker",
)


def _request(config):
    """The package request of a configuration (fim.core.machine_binding)."""
    from fim.core.machine_binding import package_request
    return package_request(config)


def simulator_form(name: str, data: Dict, config: Dict,
                   runtime: Optional[str] = None) -> Tuple[str, str]:
    """The Simulator Form a campaign runs with, and which rule chose it."""
    for value, source in ((runtime, FORM_PRECEDENCE[0]),
                          (_machine().simulator_form_override(), FORM_PRECEDENCE[1]),
                          (_request(config).runtime, FORM_PRECEDENCE[2]),
                          (data.get("runtime_default"), FORM_PRECEDENCE[3])):
        if value:
            return str(value).lower(), source
    # A package that ships only one form is asking for that one: a server
    # install carries native alone, and defaulting it to docker fails on a
    # machine that has no image and needs none.
    forms = [k for k in ("native", "docker") if (data.get("runtime") or {}).get(k)]
    if len(forms) == 1:
        return forms[0], FORM_PRECEDENCE[4]
    if _machine().package_root(name):
        return "native", FORM_PRECEDENCE[5]
    return "docker", FORM_PRECEDENCE[6]


def resolve_simulator(config: Dict, core_version: str,
                      runtime: Optional[str] = None) -> Optional[ResolvedSimulator]:
    """Resolve ``config['simulator']`` or return None when the config uses
    explicit binary paths instead."""
    request = _request(config)
    ref = request.simulator
    if not ref:
        return None
    name, version = parse_package_ref(ref)
    path = find_manifest(name, version, request.simulator_manifest)
    data = load_manifest(path)
    if data["name"] != name:
        raise SimulatorManifestError(
            f"{path}: manifest is for {data['name']!r}, campaign asked for {name!r}")
    if version and str(data["version"]) != version:
        raise SimulatorManifestError(
            f"{path}: manifest version {data['version']} != requested {version}")
    if not core_in_range(data["core"], core_version):
        raise SimulatorManifestError(
            f"{name}@{data['version']} requires hfim {data['core']}, "
            f"this core is {core_version}")
    form, _ = simulator_form(name, data, config, runtime)
    if form not in ("docker", "native"):
        raise SimulatorManifestError(f"HFIM_RUNTIME must be docker or native, got {form!r}")
    rt = (data.get("runtime") or {}).get(form)
    if not rt:
        raise SimulatorManifestError(
            f"{name}@{data['version']} has no {form!r} runtime form")
    if form == "native":
        root = _subst(rt.get("root") or str(path.parent), "")
        if not _machine().package_root(name):
            _machine().export_package_root(name, str(path.parent))
            root = _subst(rt.get("root") or str(path.parent), "")
    else:
        root = rt.get("root") or "/"
    def paths(d: Dict) -> Dict[str, str]:
        return {k: _subst(v, root) for k, v in (d or {}).items()}
    configs = {}
    scripts = data.get("configs") or {}   # the package's gem5 config scripts
    for k, v in scripts.items():
        configs[k] = v if os.path.isabs(str(v)) else os.path.join(root, str(v))
    return ResolvedSimulator(
        name=name, version=str(data["version"]), form=form, root=root,
        image=rt.get("image") if form == "docker" else None,
        binaries=paths(rt.get("binary")), configs=configs,
        env=paths(data.get("env")), backends=list(data.get("backends") or []),
        sdk=dict(data.get("sdk") or {}), boards=list(data.get("boards") or []),
        firmware=list(data.get("firmware") or []),
        gdb=_subst(rt["gdb"], root) if rt.get("gdb") else None,
        # What machine/cpu this simulator actually implements. The
        # c906fdv the QEMU controller defaults to is a XuanTie model an
        # upstream QEMU build does not carry, so a package that says
        # `cpu: rv64` must be believed over the controller's default.
        archs={k: dict(v or {}) for k, v in (data.get("archs") or {}).items()},
        plugins=paths(rt.get("plugins")), manifest_path=str(path), raw=data,
        description=" ".join(str(data.get("description") or "").split()),
        prebuilt=prebuilt_of(path.parent) if form == "docker" else None,
    )


# ---------------------------------------------------------------------------
# Package SOURCE lookup (for gates and tests that pin the injector's C++).
# The binaries come from the image or the native install; the source tree
# is only needed by developers and by the gates that assert on it.
# ---------------------------------------------------------------------------

def providers_of_cpu(arch: str, cpu: str) -> List[str]:
    """The registered packages whose manifest lists `cpu` for `arch`."""
    reg = _machine().hfim_home() / "simulators"
    found = []
    for path in sorted(reg.glob("*/*/manifest.yaml")) if reg.is_dir() else []:
        try:
            data = read_package_file(path) or {}
        except (OSError, yaml.YAMLError):
            continue
        cpus = ((data.get("archs") or {}).get(arch) or {}).get("cpus") or []
        if cpu in [str(c) for c in cpus]:
            found.append(f"{data.get('name')}@{data.get('version')}")
    return found


# What a package may declare about one of its platforms (manifest key
# `platforms.<name>`, `se` for the default one). Each key is optional: a key
# the package leaves out is not checked, so an older manifest, or a package
# that declares nothing, runs as before.
PLATFORM_SUPPORT_KEYS = ("faults", "caches", "observable_outputs")


def platform_support(sim: Optional["ResolvedSimulator"], platform: str) -> Dict[str, Any]:
    """What `sim`'s manifest declares that `platform`'s scripts accept
    (`platforms.<platform>`), {} when it declares nothing. Raises
    SimulatorManifestError for a declaration that is not well formed."""
    if sim is None:
        return {}
    me = f"{sim.name}@{sim.version}"
    platforms = (sim.raw or {}).get("platforms") or {}
    if not isinstance(platforms, dict):
        raise SimulatorManifestError(f"{me}: manifest platforms must be a mapping of "
                                     f"platform name to what it supports")
    decl = platforms.get(platform) or {}
    if not isinstance(decl, dict):
        raise SimulatorManifestError(f"{me}: manifest platforms.{platform} must be a mapping")
    unknown = sorted(set(decl) - set(PLATFORM_SUPPORT_KEYS))
    if unknown:
        raise SimulatorManifestError(
            f"{me}: manifest platforms.{platform} has unknown key(s) {unknown}; "
            f"this hfim reads {list(PLATFORM_SUPPORT_KEYS)}")
    for key in ("faults", "caches"):
        value = decl.get(key)
        if value is not None and (isinstance(value, str) or not isinstance(value, list)
                                  or not all(isinstance(v, str) for v in value)):
            raise SimulatorManifestError(
                f"{me}: manifest platforms.{platform}.{key} must be a list of names")
    if "observable_outputs" in decl and not isinstance(decl["observable_outputs"], bool):
        raise SimulatorManifestError(
            f"{me}: manifest platforms.{platform}.observable_outputs must be true or false")
    return dict(decl)


def check_platform(sim: Optional["ResolvedSimulator"], platform: str, faults: List[str],
                   caches: List[str], observable_outputs: bool) -> None:
    """Stop a campaign that asks a platform for what its package declares the
    platform's scripts do not do, before the build and the Golden run,
    instead of inside the simulator process. `faults` are the campaign's
    fault targets, `caches` the optional cache levels it enables, and
    `observable_outputs` whether it compares observable variables."""
    decl = platform_support(sim, platform)
    if not decl:
        return
    me = f"{sim.name}@{sim.version}"
    where = f"gem5_platform {platform}" if platform != "se" else "the default platform (se)"
    listed = decl.get("faults")
    if listed is not None:
        bad = [f for f in faults if f and f not in listed]
        if bad:
            raise SimulatorManifestError(
                f"fault {', '.join(bad)} is not supported on {where}: {me} lists "
                f"{', '.join(listed) or 'no fault'} for it. Choose one of those, or "
                f"another platform.")
    built = decl.get("caches")
    if built is not None:
        bad = [c for c in caches if c not in built]
        if bad:
            raise SimulatorManifestError(
                f"gem5 would build {', '.join(bad)} (from cache_config, the board or by "
                f"default), which {where} does not have: {me} builds "
                f"{', '.join(built) or 'no cache'} on it. Turn it off in cache_config or the "
                f"board (for an L2: l2_enabled: false and no l2_size).")
    if observable_outputs and decl.get("observable_outputs") is False:
        raise SimulatorManifestError(
            f"observable_outputs are not supported on {where}: {me} compares the console "
            f"output there. Remove observable_outputs from the campaign.")


def check_cpu(sim: Optional["ResolvedSimulator"], arch: str, cpu: str, origin: str,
              template_pin: Optional[str] = None) -> None:
    """Stop a run whose CPU the pinned package does not provide, before QEMU
    starts with a model it lacks and fails in a way that names neither.
    `origin` says who asked for the CPU; `template_pin` is the template's
    simulator when the campaign pinned another one, so the fix can be to
    follow the template. A package whose manifest lists no CPUs for the
    arch is checked against what its QEMU answers to `-cpu help`; one that
    cannot say either is not checked."""
    if sim is None:
        return
    have = _machine().qemu_cpus(sim, arch)
    if not have or cpu in have:
        return
    me = f"{sim.name}@{sim.version}"
    others = [p for p in providers_of_cpu(arch, cpu) if p != me]
    if template_pin and canonical_ref(template_pin) != me:
        fix = (f"This campaign pins {me}, but its template pins {template_pin}: delete "
               f"simulator: from the campaign to follow the template")
    elif others:
        fix = f"{others[0]} provides it: pin simulator: {others[0]}"
    else:
        fix = "No installed package lists it; `hfim sim list` shows what is installed"
    # The package's own default is what ran before the board named a CPU,
    # so it is the one to name for keeping that on purpose.
    default = str((sim.archs.get(arch) or {}).get("cpu") or "")
    keep = (f"qemu_cpu: {default} in the campaign ({me}'s default) or another one it lists"
            if default in have else "qemu_cpu: in the campaign to one it lists")
    raise SimulatorManifestError(
        f"{origin} asks for CPU {cpu} ({arch}), which {me} does not provide "
        f"(it lists {', '.join(have)}). {fix}. Or set {keep}, to run on that CPU "
        f"on purpose.")


def find_package_source(name: str = "hfim-sim-gem5",
                        core_root: Optional[str] = None) -> Optional[Path]:
    """Return the checkout of a simulator package, or None.

    Order: ``$HFIM_SIM_<NAME>`` (a native install root IS the checkout),
    ``$HFIM_HOME/simulators/<name>/<latest>`` when it carries sources, then
    a sibling checkout next to core (``<core>/../<name>``).
    """
    env_root = _machine().package_root(name)
    cands: List[Path] = []
    if env_root:
        cands.append(Path(env_root).expanduser())
    home = _machine().hfim_home()
    reg = home / "simulators" / name
    if reg.is_dir():
        cands.extend(sorted((d for d in reg.iterdir() if d.is_dir()),
                            key=lambda d: _vtuple(d.name), reverse=True))
    root = Path(core_root) if core_root else Path(__file__).resolve().parents[2]
    cands.append(root.parent / name)
    for c in cands:
        if (c / "manifest.yaml").is_file() and (c / "integration").is_dir():
            return c
    return None


def find_sdk(version: Optional[str] = None,
             start: Optional[Path] = None,
             within: Optional[str] = None) -> Optional[Path]:
    """Locate the hfim-sdk, or None.

    The SDK compiles a benchmark, so it is found the way a person would
    find it: an explicit export, then the registry (a release copied into
    $HFIM_HOME/sdk/<version>, or a link to a checkout), then a sibling
    checkout. A template pins the versions it was written against, `within`
    (a range, sdk_range); `version` is the older "this one or newer". The
    registry is searched newest first, so an older version a template pins
    is found while a newer one stays installed beside it.
    """
    candidates = []
    root = _machine().sdk_root()
    if root:
        candidates.append(Path(root).expanduser())
    home = _machine().hfim_home()
    reg = home / "sdk"
    if reg.is_dir():
        found = sorted((d for d in reg.iterdir() if (d / "manifest.yaml").is_file()),
                       key=lambda d: _vtuple(d.name), reverse=True)
        candidates.extend(found)
    here = Path(start or Path.cwd()).resolve()
    for base in (here, *here.parents):
        candidates.append(base / "hfim-sdk")
        candidates.append(base.parent / "hfim-sdk")
    for c in candidates:
        if not (c / "manifest.yaml").is_file() or not (c / "build.sh").is_file():
            continue
        if version or within:
            have = _sdk_version(c / "manifest.yaml")
            if not have or (version and _vtuple(have) < _vtuple(version)):
                continue
            if within and not core_in_range(within, have):
                continue
        return c
    return None


def find_template_sdk(start: Optional[Path] = None) -> Optional[Path]:
    """The hfim-sdk a benchmark under `start` builds with: the newest one
    inside the range its template's hfim.yaml pins. The
    build and the Build Record's Toolchain both ask here, so they always
    name the same SDK."""
    from fim.core.configuration.template_pins import template_pins
    pins = template_pins(start)
    return find_sdk(start=start, within=sdk_range(pins.sdk) if pins else None)


def _sdk_version(path: Path) -> Optional[str]:
    """The SDK's declared version, or None.

    Read on its own rather than through load_manifest: that one enforces
    the simulator schema (runtime forms, binaries, backends), and the SDK
    is a compiler, not something a campaign runs on.
    """
    try:
        data = read_package_file(path) or {}
    except (OSError, yaml.YAMLError):
        return None
    v = data.get("version")
    return str(v) if v is not None else None


def resolve_probe(config: Dict, core_version: str) -> Optional[Tuple[Dict, str]]:
    """Resolve ``config['probe']`` to (manifest, package root).

    A probe package carries a GDB server for physical boards (OpenOCD, a
    J-Link GDB server, ...). Looked up like a simulator: ``probe_manifest``,
    then ``$HFIM_PROBE_<NAME>``, then ``$HFIM_HOME/probes/<name>/<version>``.
    None when the campaign names no probe.
    """
    request = _request(config)
    ref = request.probe
    if not ref:
        return None
    name, version = parse_package_ref(ref, "probe")
    path = find_manifest(name, version, request.probe_manifest, kind="probe")
    data = read_package_file(path) or {}
    for key in ("name", "version", "core", "server"):
        if key not in data:
            raise SimulatorManifestError(f"{path}: probe manifest lacks {key!r}")
    if data["name"] != name:
        raise SimulatorManifestError(
            f"{path}: manifest is for {data['name']!r}, campaign asked for {name!r}")
    if version and str(data["version"]) != version:
        raise SimulatorManifestError(
            f"{path}: manifest version {data['version']} != requested {version}")
    if not core_in_range(data["core"], core_version):
        raise SimulatorManifestError(
            f"{name}@{data['version']} requires hfim {data['core']}, "
            f"this core is {core_version}")
    return data, str(path.parent)
