# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The ``hfim`` command line.

One entry point for the controller. Everything it does, it does by calling
the same modules a script would:

    hfim doctor                  what is installed, and can it run
    hfim run <campaign.yaml>     one campaign, inline, on this machine
    hfim golden <benchmark>      the reference run a campaign compares against
    hfim golden list|prune       the Goldens on disk, and removing them on request
    hfim init <template> <dir>   start a campaign repository from a template
    hfim setup                   install what that template pins, into $HFIM_HOME
    hfim sim list|install        simulator packages; hfim sdk install, the SDK
    hfim update [version]        this tool, at the latest release by default
    hfim uninstall               what hfim installed here, listed, then removed
    hfim results push|fetch|url  the bulk artifacts of a campaign
    hfim server install|update   install and operate the Server Infrastructure

Server deployments install hfim-server as well, which adds the gateway,
worker and TCP commands; nothing here needs it.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import pathlib
import shutil
import time
import subprocess
import sys
import warnings
from pathlib import Path
from typing import List, Optional, Tuple

from fim import DOCS_URL, __version__


INSTALL_GUIDE = f"{DOCS_URL}/README.md#install"


def _cmd_update(args: argparse.Namespace) -> int:
    """Reinstall this tool at a chosen version.

    With no version, the latest release on PyPI; `hfim update v1.15.6`
    installs that release. `hfim update main` installs the main branch from
    git, and any other branch or tag is taken from git as given. With
    HFIM_PACKAGE_ORG set, releases are that mirror's v* tags. The install
    runs with what installed this hfim: pipx (`pipx install --force`), the
    pip of the virtual environment it runs in, or `pip install --user` for
    a user install.

    pipx with its uv backend cannot `install --force` over an existing
    environment ("A virtual environment already exists"). When that fails,
    the same requirement goes through `pipx runpip`, the pip of the
    environment hfim runs in, which every pipx backend supports.
    """
    from fim.core.simulator_manifest import _vtuple
    from fim.install.remote import InstallError, core_releases, core_requirement

    target = args.version
    if not target:
        try:
            versions = core_releases(timeout=30)
        except InstallError as e:
            print(f"could not list the hfim releases: {e}")
            print(f"Name the release to install instead: `hfim update v{__version__}`")
            return 1
        if not versions:
            print("hfim has no releases; `hfim update main` installs the main branch.")
            return 1
        target = "v" + max(versions, key=_vtuple)
        print(f"the latest hfim release is {target}")
    spec = core_requirement(target)

    from fim.install import self_install
    how = self_install.current()
    fallback = None
    if how.method == self_install.PIPX:
        cmd = ["pipx", "install", "--force", spec]
        fallback = ["pipx", "runpip", Path(sys.prefix).name, "install", "--upgrade", spec]
        if spec.startswith("git+"):
            fallback.insert(-1, "--force-reinstall")
        missing = "pipx is not on PATH. Install it, then run this again."
    elif how.method in (self_install.VENV, self_install.USER):
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", spec]
        if how.method == self_install.USER:
            cmd.insert(4, "--user")
        if spec.startswith("git+"):
            cmd.insert(-1, "--force-reinstall")   # a branch may keep its version number
        missing = f"{sys.executable} cannot run pip."
    else:
        print(f"hfim {__version__} runs from {sys.prefix}, which is not a pipx "
              f"install, a virtual environment or a user install.")
        print("Update it the way you installed it, or install it in a virtual environment:")
        print("  python3 -m venv ~/.hfim && ~/.hfim/bin/pip install hfim-cli")
        return 1

    # "-> main" names a branch, not a version, and the installer then reports
    # a number the line above never mentioned. Say where it is going from
    # and let the installer say what arrived.
    print(f"updating hfim {__version__} (installing {spec})")
    print("  " + " ".join(cmd))
    if args.dry_run:
        return 0
    try:
        rc = subprocess.run(cmd).returncode
        if rc != 0 and fallback:
            print("pipx could not reinstall over the existing environment; "
                  "installing into it instead:")
            print("  " + " ".join(fallback))
            rc = subprocess.run(fallback).returncode
    except FileNotFoundError:
        print(missing)
        return 1
    if rc == 0:
        print("\nRun `hfim doctor` to confirm the version it reports.")
    return rc


def _update_checkout(source: Path, no_update: bool,
                     dry_run: bool = False) -> Optional[bool]:
    """Bring an existing git checkout up to its remote before installing it.

    Installing whatever happened to be on disk built a stale package for
    anyone whose checkout predated a release (hfim-sim-qemu 9.2.2 instead
    of 9.2.3, without the QEMU fix a template needed), and nothing said
    so. A clean checkout behind its upstream is fast-forwarded; one with
    local changes or commits of its own is left alone and the install
    stops, since only its owner can say which version they mean.
    Returns None when the install should not go on, else whether the
    checkout moved.
    """
    if no_update or not (source / ".git").exists():
        return False

    def git(*cmd):
        return subprocess.run(["git", "-C", str(source), *cmd],
                              capture_output=True, text=True)

    try:
        fetched = git("fetch", "--quiet")
    except FileNotFoundError:
        print("git is not on PATH; installing the checkout as it is.")
        return False
    upstream = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode != 0:
        print(f"{source} tracks no remote branch; installing it as it is.")
        return False
    upstream = upstream.stdout.strip()
    if fetched.returncode != 0:
        print(f"could not reach {upstream.split('/')[0]} "
              f"({fetched.stderr.strip() or 'git fetch failed'}); installing "
              f"the checkout as it is, which may not be the latest.")
        return False
    behind = int(git("rev-list", "--count", "HEAD..@{u}").stdout.strip() or 0)
    if behind == 0:
        print(f"up to date with {upstream}")
        return False
    ahead = int(git("rev-list", "--count", "@{u}..HEAD").stdout.strip() or 0)
    dirty = git("status", "--porcelain", "--untracked-files=no").stdout.strip()
    if ahead or dirty:
        why = "local changes" if dirty else f"{ahead} commit(s) of its own"
        print(f"{source} is {behind} commit(s) behind {upstream} and has {why}, "
              f"so it was not updated. Update it yourself (git pull), or pass "
              f"--no-update to install it as it is.")
        return None
    old = git("rev-parse", "--short", "HEAD").stdout.strip()
    if dry_run:
        print(f"{source} would be updated to {upstream} ({behind} commit(s) "
              f"after {old})")
        return False
    merged = git("merge", "--ff-only", "--quiet", "@{u}")
    if merged.returncode != 0:
        print(f"could not update {source}: {merged.stderr.strip()}")
        return None
    new = git("rev-parse", "--short", "HEAD").stdout.strip()
    print(f"updated {source} to {upstream} ({old} -> {new}, {behind} commit(s))")
    return True


def _cmd_sdk_install(args: argparse.Namespace) -> int:
    """`hfim sdk install [VERSION | RANGE] [--path CHECKOUT]`, and `hfim sdk
    update`.

    A release goes into $HFIM_HOME/sdk/<version>: the files git tracks at
    tag v<version> and .hfim-commit, the highest tag inside the range asked
    for. With no version, inside a campaign repository, the range is the
    one hfim.yaml pins (`sdk: "hfim-sdk>=1.3,<2"`); outside one, the latest
    release. Nothing is cloned into the working directory.

    --path registers a checkout as a link instead, for people who develop
    the SDK: a pull in the checkout reaches every build, and doctor says
    "linked checkout, not a release". A directory given in place of the
    version is taken as --path.
    """
    from fim.core.configuration.template_pins import template_pins
    from fim.core.simulator_manifest import highest_in_range, sdk_range
    from fim.install import sdk as S
    from fim.install.home import sdk_dir
    from fim.install.remote import InstallError, package_url, remote_tags

    spec, path = getattr(args, "spec", None), getattr(args, "checkout", None)
    if spec and not path and Path(spec).expanduser().is_dir():
        spec, path = None, spec
    dry_run = getattr(args, "dry_run", False)
    try:
        if path:
            source = Path(path).expanduser().resolve()
            if _update_checkout(source, getattr(args, "no_update", False), dry_run) is None:
                return 1
            if dry_run:
                return 0
            S.link_checkout(source)
        else:
            rng = S.spec_range(spec)
            if not spec:
                pins = template_pins()
                if pins is not None and pins.sdk:
                    rng = sdk_range(pins.sdk)
                    print(f"hfim.yaml pins {pins.sdk}")
            if dry_run:
                tags = remote_tags(package_url(S.SDK))
                version = highest_in_range(tags, rng)
                print(f"would install hfim-sdk@{version} into {sdk_dir() / str(version)}"
                      if version else f"no hfim-sdk release is inside {rng}")
                return 0
            S.install_release(rng)
    except InstallError as e:
        print(f"hfim-sdk: {e}")
        return 1
    print("\nRun `hfim doctor` to confirm it is found.")
    return 0


def _project_build(start: Optional[Path] = None) -> Optional[Tuple[Path, List[str]]]:
    """The build command the campaign repository's hfim.yaml declares.

    A template whose benchmarks the SDK cannot compile (a Zephyr kernel
    and the firmware that boots it, say) names its own command under
    `build:`. Returns the repository root and the command, or None when
    there is no hfim.yaml above `start` (the benchmark being built; the
    working directory when none is given) or it declares no build. Found
    from the benchmark, the build and its Build Record describe the same
    repository wherever `hfim run` is started.
    """
    import shlex
    import yaml
    from fim.core.configuration.sources import read_yaml
    here = Path(start or Path.cwd()).resolve()
    for d in (here, *list(here.parents)[:3]):
        manifest = d / "hfim.yaml"
        if manifest.is_file():
            try:
                build = (read_yaml(str(manifest)) or {}).get("build")
            except (OSError, yaml.YAMLError):
                return None
            if isinstance(build, str) and build.strip():
                cmd = shlex.split(build)
                cmd[0] = str((d / cmd[0]).resolve()) if not Path(cmd[0]).is_absolute() else cmd[0]
                return d, cmd
            return None
    return None


def _cmd_build(args: argparse.Namespace) -> int:
    """`hfim build [--on NAME | --local] <benchmark dir>`: here, or on the
    Server the Location Choice names. On a Server the Build
    stays there, kept in the Workspace by its Build Record Key."""
    rest = _take_location_flags(args, list(args.rest))
    machine = _location(args, Path(args.benchmark))
    if machine is None:
        return 2
    if machine is not _HERE:
        from fim.remote.commands import build_or_golden_remote
        return build_or_golden_remote(machine, "build", args.benchmark, rest,
                                      detach=getattr(args, "detach", False))
    if getattr(args, "detach", False) or getattr(args, "no_fetch", False):
        print("hfim: --detach and --no-fetch apply on a Server; this build runs here")
        return 2
    if _core_refused(Path(args.benchmark)):
        return 1
    args.rest = rest
    if _project_build(Path(args.benchmark)) is None and not _with_the_pinned_package(args):
        return 1
    return _build_local(args)


# build.sh options that choose the compiler, the target or the boot layer:
# with one of them the command line says what to build with.
_BUILD_CHOICES = ("--arch", "--target", "--cc", "--toolchain", "--startup", "--settings-given")


def _with_the_pinned_package(args: argparse.Namespace) -> bool:
    """`hfim build` inside a template: the target, the compiler and the
    image `hfim run` builds with, put into `args`; what the command line
    gives build.sh comes after them and wins. False when that Build is
    refused (said here)."""
    from fim.core.artifacts import BuildRefused
    from fim.core.artifacts.adapters.sdk import template_invocation
    from fim.core.configuration.template_pins import template_pins
    from fim.core.simulator_manifest import find_template_sdk
    pins = template_pins(Path(args.benchmark))
    if (pins is None or pins.error or not pins.simulator
            or any(a.split("=")[0] in _BUILD_CHOICES for a in args.rest)):
        return True
    sdk = find_template_sdk(pins.root)
    if sdk is None:
        return True     # _build_local says how to install it
    try:
        view = template_invocation(pins, Path(args.benchmark).resolve().name, sdk)
    except BuildRefused as e:
        print(f"{args.benchmark}: {e}")
        return False
    if view is None:
        print(f"{pins.simulator}, which this template pins, is not installed (`hfim setup` "
              f"installs it); building with a compiler of this machine", flush=True)
        return True
    args.rest = [*view.arguments, *args.rest]
    args.env, args.image, args.defaults = view.environment(), view.image, True
    return True


def _core_refused(start: Path) -> bool:
    """Whether this hfim is outside the `core:` range the template
    above `start` pins, said with the `hfim update` that fixes it. run,
    golden and build ask before they do anything here; on a
    Server the Server's own core is what the range is checked against."""
    from fim.install.template import core_refusal
    refusal = core_refusal(start)
    if refusal:
        print(f"hfim: {refusal}")
    return refusal is not None


def _build_local(args: argparse.Namespace) -> int:
    """Compile a benchmark: with the template's own build command when its
    hfim.yaml declares one, else with the registered SDK.

    Calling ../hfim-sdk/build.sh works only from a directory that sits
    beside the checkout. Resolving the SDK the way every other component
    is resolved means the command reads the same wherever it runs: inside
    the range the template pins, from the repository root, which is where
    the Build Record's Toolchain looks too.
    """
    from fim.core.configuration.template_pins import template_pins
    from fim.core.simulator_manifest import find_template_sdk, sdk_install_command

    project = _project_build(Path(args.benchmark))
    if project is not None:
        root, cmd = project
        bench = str(Path(args.benchmark).resolve())
        # flush: the build writes straight to the terminal, and this line
        # otherwise lands after all of its output.
        print(f"building {args.benchmark} with the template's {Path(cmd[0]).name}", flush=True)
        try:
            return subprocess.run([*cmd, bench, *args.rest], cwd=str(root)).returncode
        except (FileNotFoundError, PermissionError) as e:
            print(f"hfim.yaml names build: {' '.join(cmd)}, which cannot run: {e}")
            return 1

    pins = template_pins(Path(args.benchmark))
    sdk = find_template_sdk(pins.root if pins is not None else Path(args.benchmark))
    if sdk is None:
        pin = pins.sdk if pins is not None else None
        print(f"hfim-sdk{' inside ' + pin if pin else ''} is not installed. Install it with "
              f"`{sdk_install_command(pin)}`")
        return 1

    script = sdk / "build.sh"
    cmd = [str(script), args.benchmark, *args.rest]
    if (getattr(args, "defaults", False)
            or not any(a in args.rest for a in ("--optflag", "--runtime", "--toolchain"))):
        # A benchmark directory holds no configuration: the
        # Build Settings are a campaign's, and build.sh reads no fim.yaml.
        print(f"building {Path(args.benchmark).name} with the SDK's default build settings; "
              f"a campaign that sets build_* builds with `hfim run <campaign>`", flush=True)
    image = getattr(args, "image", None)
    if image:
        cmd = _in_image(image, Path(args.benchmark), sdk, args.rest)
        print(f"building {Path(args.benchmark).name} in {image}, with its compiler",
              flush=True)
    try:
        return subprocess.run(cmd, env=getattr(args, "env", None)).returncode
    except FileNotFoundError:
        print(f"{script} is missing from the registered SDK at {sdk}.")
        return 1


def _in_image(image: str, benchmark: Path, sdk: Path, rest: List[str]) -> List[str]:
    """build.sh run inside a simulator image. The repository and the SDK
    are mounted at their own absolute paths, so every path in the
    arguments means the same inside; the Build runs as this user, so its
    files are not left owned by root. HFIM_SDK_IN_CONTAINER keeps build.sh
    from looking for yet another image."""
    bench = benchmark.resolve()
    sdk = sdk.resolve()
    root = next((d for d in (bench, *bench.parents) if (d / "hfim.yaml").is_file()),
                bench.parent.parent)
    cmd = ["docker", "run", "--rm", "-e", "HFIM_SDK_IN_CONTAINER=1", "-e", "HOME=/tmp",
           "-w", str(bench), "-v", f"{root}:{root}"]
    if not sdk.is_relative_to(root):
        cmd += ["-v", f"{sdk}:{sdk}:ro"]
    if hasattr(os, "getuid"):
        cmd += ["--user", f"{os.getuid()}:{os.getgid()}"]
    return [*cmd, image, str(sdk / "build.sh"), str(bench), *rest]


def _cmd_probe_list(args: argparse.Namespace) -> int:
    """Every probe package installed in $HFIM_HOME/probes."""
    from fim.core.simulator_manifest import read_package_file
    from fim.install import probes as P
    found = P.registered()
    if not found:
        print(f"no probe package installed in {P.registry()}")
        return 0
    for name, version, entry in found:
        data = read_package_file(entry / "manifest.yaml") or {}
        print(f"{name}@{version}  core{data.get('core', '?')}")
        text = " ".join(str(data.get("description") or "").split())
        if text:
            print(f"    {text}")
        print(f"    {P.origin(entry)}")
    return 0


def _cmd_probe_install(args: argparse.Namespace) -> int:
    """`hfim probe install [NAME[@VERSION]] [--path CHECKOUT]`: install a
    probe package into $HFIM_HOME/probes. With no name, inside
    a campaign repository, the probe its template pins."""
    from fim.core.configuration.template_pins import template_pins
    from fim.core.simulator_manifest import SimulatorManifestError, parse_package_ref
    from fim.install import probes as P
    if args.checkout:
        return P.install_from(Path(args.checkout).expanduser().resolve(),
                              f"checkout {Path(args.checkout).expanduser().resolve()}")
    ref = args.package
    if not ref:
        pins = template_pins()
        ref = pins.probe if pins is not None else None
        if not ref:
            print("Which probe? hfim knows these packages:")
            for line in P.listing(online=True):
                print(line)
            print("Name one (hfim probe install <name>[@<version>]), for example: "
                  "`hfim probe install openocd`. Outside a template that pins one "
                  "there is no default.")
            return 2
    try:
        name, version = parse_package_ref(ref, "probe")
    except SimulatorManifestError as e:
        print(e)
        return 2
    return P.install_release(name, version, reinstall=args.reinstall)


def _cmd_sim_install(args: argparse.Namespace) -> int:
    """`hfim sim install [NAME[@VERSION]] [--path CHECKOUT]`, and `hfim sim
    update`: build and register a simulator package.

    A release is built from a clone of its tag in $HFIM_HOME/tmp, removed
    after the build. With no name, inside a campaign
    repository, the package hfim.yaml pins is installed; outside one, the
    known packages are listed with what each is, and nothing is installed,
    since picking one would be a guess. The description is printed before
    the build starts.

    --path builds a checkout where it is, for people who develop a package,
    bringing a clean one up to its remote first (--no-update takes it as it
    is). A directory given as the second argument is the checkout, as
    before 1.14; the Server's provisioning passes it that way.

    Registering here makes the CLI the owner of its own registry, whatever
    a package's build script does.
    """
    from fim.core.configuration.template_pins import template_pins
    from fim.core.simulator_manifest import (
        SimulatorManifestError, install_command, parse_package_ref,
    )
    from fim.install import simulators as S

    name, version = args.package, None
    path = getattr(args, "checkout", None) or args.path
    updating = getattr(args, "sim_command", None) == "update"
    dry_run = getattr(args, "dry_run", False)
    if name and not path and ("/" in name or name.startswith(".")) and Path(name).expanduser().is_dir():
        name, path = None, name
    try:
        if name:
            name, version = parse_package_ref(name)
        pins = template_pins()
        pin = (parse_package_ref(pins.simulator)
               if pins is not None and pins.simulator else None)
    except SimulatorManifestError as e:
        print(e)
        return 2

    if path:
        source = Path(path).expanduser().resolve()
        manifest = source / "manifest.yaml"
        if not manifest.is_file():
            print(f"{source} does not look like a simulator package (no manifest.yaml).")
            return 1
        moved = _update_checkout(source, getattr(args, "no_update", False), dry_run)
        if moved is None:
            return 1
        if dry_run:
            return 0
        data = S.manifest_data(manifest)
        name = name or data.get("name")
        version = data.get("version")
        if not name or not version:
            print(f"{manifest} declares no name or no version.")
            return 1
        entry = _machine().hfim_home() / "simulators" / str(name) / str(version)
        if (updating and not moved and (entry / "manifest.yaml").is_file()
                and not getattr(args, "rebuild", False)):
            print(f"{name}@{version} is already built and registered; nothing to "
                  f"update. Pass --rebuild to build it again.")
            return 0
        rc = S.build_and_register(str(name), source, data,
                                  no_build=getattr(args, "no_build", False),
                                  origin={"source": str(source)})
    else:
        if name is None:
            if pin is None:
                print("Which simulator? hfim knows these packages:")
                for line in S.listing(online=True):
                    print(line)
                print("In a campaign repository, `hfim setup` installs the one its template "
                      "pins. Otherwise name one, for example: `hfim sim install qemu`")
                return 1
            name, version = pin
            print(f"hfim.yaml pins {pins.simulator}")
        elif version is None and pin is not None and pin[0] == name:
            version = pin[1]
            print(f"hfim.yaml pins {pins.simulator}")
        unknown = not S.is_known(name)
        if not unknown and name not in S.KNOWN and not any(n == name for n, _, _ in S.registered()):
            # A name this core does not list resolves by the prefix rule
            # (HFIM_PACKAGE_ORG/<name>), so a new package installs the day
            # it is tagged; one that is not there is most likely a typo.
            from fim.install.remote import InstallError, package_url, remote_tags
            try:
                remote_tags(package_url(name))
            except InstallError as e:
                print(f"{name}: {e}")
                unknown = True
        if unknown:
            print(f"unknown simulator {name!r}. hfim knows these packages:")
            for line in S.listing():
                print(line)
            print("A package of your own builds from its checkout: "
                  "`hfim sim install --path <checkout>`")
            return 1
        if updating and not any(n == name for n, _, _ in S.registered()):
            print(f"{name} is not installed, so there is nothing to update. "
                  f"Install it with `{install_command(name, version)}`")
            return 1
        if dry_run:
            # The tag it would install from, or why there is none: the
            # real install stops there before cloning.
            from fim.install.remote import InstallError
            try:
                version, commit = S.release_tag(name, version)
            except InstallError as e:
                print(e)
                return 1
            print(f"would install {name}@{version} from its release tag v{version} "
                  f"({commit[:7]})")
            return 0
        rc = S.install_release(name, version, no_build=getattr(args, "no_build", False),
                               rebuild=getattr(args, "rebuild", False),
                               from_source=getattr(args, "from_source", False))
    if rc == 0:
        print("\nRun `hfim doctor` to confirm it is found.")
    return rc


def _cmd_server(args: argparse.Namespace) -> int:
    from fim.provision.commands import server_command
    return server_command(args)


def _cmd_setup(args: argparse.Namespace) -> int:
    """`hfim setup [--dry-run]`: what the template pins, installed, ending
    with doctor's report."""
    from fim.install.setup import setup
    return setup(args.dry_run, doctor=lambda: _cmd_doctor(argparse.Namespace(on=None, json=False)),
                 from_source=getattr(args, "from_source", False))


def _cmd_uninstall(args: argparse.Namespace) -> int:
    """`hfim uninstall [--yes]`."""
    from fim.install.uninstall import uninstall
    return uninstall(args.yes)


def _cmd_sampling_plan(args: argparse.Namespace) -> int:
    """Size a fixed campaign up front (Leveugle et al., DATE 2009)."""
    from fim.analysis.sampling import leveugle_sample_size
    try:
        n = leveugle_sample_size(args.margin, args.confidence, args.p,
                                 population=args.population,
                                 with_replacement=args.with_replacement)
    except ValueError as e:
        print(f"hfim: {e}", file=sys.stderr)
        return 2
    form = ("infinite population" if args.population is None or args.with_replacement
            else f"finite population N={args.population}")
    print(f"n = {n}  (margin {args.margin}, confidence {args.confidence:.0%}, "
          f"p = {args.p}, {form})")
    return 0


def _cmd_sampling_combine(args: argparse.Namespace) -> int:
    """Weighted total over separate per-zone campaigns."""
    import json as _json
    from fim.analysis.sampling_report import CombineRefused, combine
    groups = {}
    for g in args.group:
        zone, _, name = g.partition("=")
        if not name:
            print(f"hfim: --group takes ZONE=NAME, got {g!r}", file=sys.stderr)
            return 2
        groups[zone] = name
    try:
        out = combine(args.runs, args.outcome, args.confidence, args.interval, groups,
                      args.allocate, args.margin)
    except CombineRefused as e:
        print(f"hfim: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(_json.dumps(out, indent=2, default=str))
        return 0
    w = out["weighted"]
    ci = w["interval"]
    print(f"{args.outcome} weighted by zone size: {w['estimate']:.5f} "
          f"[{ci['lower']:.5f}, {ci['upper']:.5f}] (+/-{ci['half_width']:.5f}, "
          f"{ci['method']}, n_eff {w['effective_n']:.0f})")
    iw = out["injection_weighted"]
    print(f"{args.outcome} weighted by injections (not a population estimate): "
          f"{iw['estimate']:.5f}")
    for z in out["zones"]:
        print(f"  {z['zone']}: {z['successes']}/{z['n']}, size {z['space']} "
              f"(weight {z['weight']:.4f})")
        if "weighted" in z:
            sub = z["weighted"]["interval"]
            print(f"    {', '.join(z['members'])} weighted by size: "
                  f"{z['weighted']['estimate']:.5f} [{sub['lower']:.5f}, {sub['upper']:.5f}]")
    if "allocation" in out:
        a = out["allocation"]
        print(f"{a['method']} allocation for +/-{a['margin']}: {a['total']} injections")
        for zone, n in a["per_zone"].items():
            print(f"  {zone}: {n}")
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    """Render a campaign's HTML report.

    fim/core/fim.py has generated these since before the CLI existed and
    no verb reached it, so the summary a person wants to show someone
    else was the one thing the tool would not produce.
    """
    # Straight to the reporter rather than through the FIM facade: its
    # constructor validates a QEMU binary, and rendering a report reads
    # CSVs. A machine that can read results but not run them should
    # still be able to produce one.
    from fim.analysis.reporter import generate_report

    args.results_dir = args.results_dir or _results_dir_default()
    campaign = args.campaign
    if campaign is None:
        latest = _latest_campaign(Path(args.results_dir))
        if latest is None:
            print(f"no campaigns under {args.results_dir}/")
            return 1
        campaign = latest.name
        print(f"latest campaign: {campaign}")
    campaign_dir = Path(args.results_dir) / campaign
    if not campaign_dir.is_dir():
        print(f"no campaign at {campaign_dir}")
        return 1
    try:
        written = generate_report(campaign, args.results_dir)
        if args.output:
            Path(args.output).write_text(Path(written).read_text())
            written = args.output
    except Exception as exc:
        print(f"could not build the report: {exc}")
        return 1
    print(f"report written to {written}")
    return 0


def _latest_campaign(results_dir: Path) -> Optional[Path]:
    """The most recently written campaign directory, or None."""
    if not results_dir.is_dir():
        return None
    runs = [d for d in results_dir.iterdir()
            if d.is_dir() and (d / "injections.csv").is_file()]
    return max(runs, key=lambda d: d.stat().st_mtime) if runs else None


def _machine():
    """This machine's facts (fim.core.machine_binding)."""
    from fim.core import machine_binding
    return machine_binding


def _results_dir_default() -> str:
    from fim.core.results_view import results_dir_default
    return results_dir_default()


def _cmd_config_keys(args: argparse.Namespace) -> int:
    """`hfim config keys [--markdown]`, generated from the Key Schema. The
    output is a page meant for a file, so the log line that importing the
    configuration package writes goes to stderr instead."""
    import contextlib
    with contextlib.redirect_stdout(sys.stderr):
        from fim.core.configuration.reference import keys_text, render
    sys.stdout.write(render() if args.markdown else keys_text())
    return 0


def _cmd_results_list(args: argparse.Namespace) -> int:
    """List the campaigns on this machine, newest last."""
    import csv
    from collections import Counter

    results_dir = Path(args.results_dir or _results_dir_default())
    if not results_dir.is_dir():
        print(f"no campaigns under {results_dir}/")
        return 0
    runs = sorted((d for d in results_dir.iterdir()
                   if d.is_dir() and (d / "injections.csv").is_file()),
                  key=lambda d: d.stat().st_mtime)
    if not runs:
        print(f"no campaigns under {results_dir}/")
        return 0
    for d in runs:
        try:
            from fim.analysis.csv_io import ensure_injections_field_limit
            ensure_injections_field_limit()
            rows = list(csv.DictReader((d / "injections.csv").open()))
        except OSError:
            continue
        counts = Counter(r.get("outcome", "?") for r in rows)
        summary = "  ".join(f"{k}:{v}" for k, v in sorted(counts.items()))
        print(f"{d.name}  {len(rows):>4} injections  {summary}")
    return 0


def _on_server_host() -> bool:
    """A Server that hfim installed: its plan is here."""
    from fim.provision.plan import server_plan_path
    return Path(server_plan_path()).is_file()


def _template_on_board(start=None) -> Tuple[bool, bool]:
    """Whether the template here runs on a physical board (its board.yaml
    has a hardware: section), and whether its build runs natively (the
    variable its toolchain's native_when names is set)."""
    from fim.core.artifacts.inputs import ProcessEnvironment, builds_natively
    from fim.core.configuration.template_pins import template_pins
    pins = template_pins(start)
    if pins is None or pins.error:
        return False, False
    return pins.board_hardware() is not None, builds_natively(pins.toolchain, ProcessEnvironment())


def _doctor_station(board: Path, named: bool = False) -> bool:
    """The station section of doctor. First the board's hardware: section,
    with the check a campaign makes of it, so a section no campaign can
    start with is found before the board is used. Then what the machine a
    physical board is plugged into needs, from hardware.host: each missing
    need prints the exact command that fixes it; hfim runs none of them.
    True when the section is valid (or there is none: a simulated board)
    and nothing is missing.
    `named`: the board came from `doctor --board`, so a board that cannot
    be read or declares no host is reported, not passed over."""
    from fim.core.configuration.template_pins import board_hardware
    from fim.core.hardware_spec import HardwareSpecError, from_sections
    from fim.core.station_host import HostSpecError, check, host_needs
    board_ref = str(board) if named else board.name
    board = board.resolve()
    if named and not board.is_file():
        print(f"station: {board_ref} cannot be read")
        return False
    ok = True
    section = board_hardware(board) or {}
    if section:
        try:
            from_sections(section, str(board.parent))
        except HardwareSpecError as exc:
            print(f"station: {board_ref}: {exc}. Correct its hardware: section; "
                  f"a campaign makes the same check and does not start")
            ok = False
    try:
        needs = host_needs(section, str(board.parent))
    except HostSpecError as exc:
        print(f"station: {exc}")
        return False
    if needs is None:
        if named:
            print(f"station: {board_ref} has no hardware.host section")
        return ok
    print(f"station: what this machine needs for the board ({board_ref})")
    for line in check(needs):
        mark = {"ok": "ok  ", "missing": "MISS", "note": "note"}[line.status]
        print(f"  {mark}  {line.what}")
        for cmd in line.fix:
            print(f"        {cmd}")
        ok = ok and line.status != "missing"
    return ok


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Report what this machine can actually run, and why not when it can't."""
    # doctor only reads state. Importing the campaign layer below brings
    # the file logger up with it, which prints a line about itself and
    # creates a logs/ directory wherever the command was run: a check
    # that reports on the machine should not leave anything on it.
    if getattr(args, "board", None):
        return 0 if _doctor_station(Path(args.board), named=True) else 1
    if getattr(args, "on", None):
        from fim.remote.commands import doctor_on
        print(f"hfim {__version__}: the route to {args.on}")
        return doctor_on(args.on)
    if getattr(args, "json", False):
        # The server section as one JSON document, for an administrator's
        # script to read. On a machine
        # with no Server Plan the section is null and the exit code is 0.
        import json as _json
        lines: list = []
        server_ok = None
        if _on_server_host():
            from fim.provision.doctor import server_doctor
            server_ok = server_doctor(out=lines.append)
        print(_json.dumps({"hfim_core": __version__,
                           "server": None if server_ok is None else
                           {"ok": server_ok, "lines": lines}}, indent=2))
        return 0 if server_ok in (None, True) else 1
    ok = True
    print(f"hfim {__version__}   (python {sys.version.split()[0]})")
    # `pip install --user` puts the command where the shell often does not
    # look; hfim then works only by its full path.
    from fim.install import self_install
    how = self_install.current()
    if how.method == self_install.USER and how.scripts and not self_install.on_path(how.scripts):
        print(f"command: {how.scripts / 'hfim'} is not on PATH; add it with")
        print(f"         {self_install.path_hint(how.scripts)}")
        print("         then open a new terminal")

    # What a campaign will actually do, not which variables exist. The
    # rule is resolve_simulator's own (simulator_form): HFIM_RUNTIME, then a
    # campaign's runtime: key, then the package (an Operator Override of a
    # Machine Binding hint wins over the file).
    runtime = _machine().simulator_form_override()
    if runtime:
        print(f"runtime: {runtime}, from HFIM_RUNTIME "
              f"(it comes before a campaign's runtime: key)")

    # A template whose board is physical runs no simulator; Docker matters
    # to it only as the build image, and not at all when its toolchain's
    # native_when variable is set. HFIM_RUNTIME=native makes it optional
    # unless an installed package runs in docker all the same (one that
    # ships no native form).
    on_board, builds_natively = _template_on_board()
    docker_optional = ((runtime == "native" and not _docker_form_packages())
                       or (on_board and builds_natively))
    if shutil.which("docker"):
        probe = subprocess.run(["docker", "info"], capture_output=True, text=True)
        docker_ready = probe.returncode == 0
        if probe.returncode == 0:
            print("docker:  running")
        elif "permission denied" in (probe.stderr or "").lower():
            # A daemon that is up but unreachable reads like a dead one,
            # and the fix is a group change rather than starting anything.
            print("docker:  running, but this user cannot reach it")
            print("         sudo usermod -aG docker $USER")
            print("         newgrp docker     # applies it to this shell")
            docker_ready = False
        else:
            print("docker:  installed but the daemon is not running")
            docker_ready = False
        if probe.returncode != 0 and not docker_optional:
            ok = False
    else:
        docker_ready = False
        print("docker:  not installed" + ("" if docker_optional else
              "  <- needed to build this template's benchmarks" if on_board else
              "  <- needed for the docker runtime"))
        if not docker_optional:
            ok = False
    if on_board and builds_natively and not docker_ready:
        print("         not needed here: the template's build runs natively")

    from fim.core.simulator_manifest import (
        SimulatorManifestError, _sdk_version, find_manifest, find_sdk, install_command,
        load_manifest, parse_package_ref, sdk_install_command, sdk_range, simulator_form,
    )
    from fim.core.configuration.template_pins import template_pins
    from fim.install import sdk as installed_sdk
    from fim.install import simulators
    from fim.install.template import check_template, core_refusal

    # The campaign repository doctor runs in, found the way a campaign finds
    # it: its template's pins are what this machine is checked against.
    pins = template_pins()
    if pins is not None and pins.core:
        refusal = core_refusal(pins.root)
        if refusal:
            print(refusal)
            ok = False

    # Root on a Server host checks the Server: root's own HFIM_HOME runs no
    # campaign, and judged as a Local Machine it made a healthy Server say
    # "not ready" (its empty registry, a stray SDK link).
    admin = _on_server_host() and hasattr(os, "geteuid") and os.geteuid() == 0
    home = _machine().hfim_home()
    print(f"registry: {home / 'simulators'}"
          + ("" if (home / "simulators").is_dir() else "  (empty)")
          + ("  (root's own; a campaign on this Server runs from the Machine Registry, "
             "under server: below)" if admin else ""))
    found = 0
    for name in simulators.names():
        try:
            path = find_manifest(name, None)
            data = load_manifest(path)
        except SimulatorManifestError:
            print(f"  {name}: not installed; install it with `{install_command(name)}`")
            continue
        # The form this package would actually run in, resolved by the
        # campaign's own rule, so the line answers "what will happen"
        # rather than naming a variable.
        forms = [k for k in ("native", "docker")
                 if (data.get("runtime") or {}).get(k)]
        form, _ = simulator_form(name, data, {})
        note = form if form in forms else f"{form}, which this package has no form for"
        print(f"  {name}@{data['version']}  runs {note}  core{data['core']}")
        text = " ".join(str(data.get("description") or "").split())
        if text:
            print(f"    {text}")
        print(f"    {simulators.origin(path.parent)}")
        from fim.core.simulator_manifest import host_runtime_status
        for line in host_runtime_status(data):
            print(f"    {line}")
        root = ((data.get("runtime") or {}).get("native") or {}).get("root")
        if form == "native" and root and "$" not in str(root):
            print(f"    native build {simulators.native_place(Path(root))}")
        found += 1

    want_sdk = None
    if pins is not None:
        if pins.error:
            print(f"template: {pins.path} cannot be read: {pins.error}")
        if pins.template:
            print(f"template: {pins.template} ({pins.path})")
            if pins.description:
                print(f"  {pins.description}")
        # Whether the template moved since this copy; the
        # answer is kept for `hfim run`'s one-line notice.
        moved = check_template(pins.root)
        if moved:
            print(moved)
        # The template pins an exact simulator version and its campaigns
        # resolve that pin. Listing whatever version is installed said "ok"
        # while every campaign would then fail to resolve it.
        if pins.simulator:
            try:
                sim_name, sim_ver = parse_package_ref(pins.simulator)
                find_manifest(sim_name, sim_ver)
                print(f"  template pins {pins.simulator}: installed")
            except SimulatorManifestError:
                print(f"  template pins {pins.simulator}: NOT installed; install it with "
                      f"`{install_command(*parse_package_ref(pins.simulator))}`")
                ok = False
        if pins.probe:
            from fim.install.probes import install_command as probe_install_command
            try:
                probe_name, probe_ver = parse_package_ref(pins.probe, "probe")
                find_manifest(probe_name, probe_ver, kind="probe")
                print(f"  template pins probe {pins.probe}: installed")
            except SimulatorManifestError:
                print(f"  template pins probe {pins.probe}: NOT installed; install it with "
                      f"`{probe_install_command(*parse_package_ref(pins.probe, 'probe'))}`")
                ok = False
        want_sdk = pins.sdk
        if not pins.error and pins.board is not None:
            ok = _doctor_station(pins.board) and ok
    # The SDK compiles a benchmark, so a machine that can run a campaign
    # but cannot build one is only half installed. Inside a repository whose
    # template builds with its own command (no sdk: pin), it needs none.
    sdk = find_sdk(within=sdk_range(want_sdk) if want_sdk else None)
    if sdk:
        print(f"  hfim-sdk@{_sdk_version(sdk / 'manifest.yaml') or '?'}  {sdk}")
        text = simulators.manifest_description(sdk / "manifest.yaml")
        if text:
            print(f"    {text}")
        print(f"    {installed_sdk.label(sdk)}")
        # A manifest is not enough to build with. A registration left as a
        # partial copy reports fine here and then fails in the compiler,
        # naming a header rather than the reason.
        missing = [f for f in ("include/hfim.h", "src/fim_instrumentation.c")
                   if not (sdk / f).is_file()]
        if missing:
            print(f"    incomplete: no {', '.join(missing)}; a release is complete: "
                  f"`{sdk_install_command(want_sdk)}`")
            ok = False
        if pins is not None and pins.sdk and not pins.error \
                and _project_build(pins.root / "benchmarks" / "x") is None:
            from fim.core.artifacts.adapters.sdk import missing_compiler
            lacking = missing_compiler(pins, sdk)
            if lacking:
                print(f"    compiler: {lacking}")
                ok = False
    elif pins is not None and not pins.sdk and not pins.error:
        print("  hfim-sdk: not needed here (the template pins none: it builds its "
              "benchmarks with its own command)")
    else:
        held = find_sdk()
        if held and want_sdk:
            print(f"  hfim-sdk: {_sdk_version(held / 'manifest.yaml')} at {held}, outside the "
                  f"{want_sdk} this template pins; install it with "
                  f"`{sdk_install_command(want_sdk)}`")
        else:
            print(f"  hfim-sdk: not installed  <- needed to build a benchmark; install it "
                  f"with `{sdk_install_command(want_sdk)}`")
        ok = False

    # Goldens are never removed by a run, so golden/ only
    # grows. A warning, not a failure: the machine can still run.
    from fim.core.artifacts.retention import golden_usage, human, size_warning
    golden_root = _golden_root_dir()
    used = golden_usage(golden_root)
    if used is not None:
        print(f"golden:  {human(used)} in {golden_root / 'golden'}")
        warning = size_warning(golden_root)
        if warning:
            print(f"  warning: {warning}")

    # On a Server that hfim installed: the installation, each Drift and
    # each failure, with one fix command. Reads only.
    if _on_server_host():
        from fim.provision.doctor import server_doctor
        server_ok = server_doctor()
        ok = server_ok and ok
        if admin:
            print("\nready: the Server above is healthy" if server_ok else
                  "\nnot ready: the server: lines above say what is missing and the "
                  "command for each")
            return 0 if server_ok else 1

    if on_board:
        print("simulator: none needed, the template runs on a physical board")
    elif not found:
        if not docker_ready and runtime != "native":
            print("\nNo simulator installed, and building one needs Docker.")
            print("Fix the docker line above first.")
            print(f"\nFull install guide: {INSTALL_GUIDE}")
            return 1
        # Installed from its release tag into $HFIM_HOME: nothing
        # to clone, nothing beside the campaign directory.
        if pins is not None and pins.simulator:
            print(f"\nNo simulator installed. `hfim setup` installs the one this template "
                  f"pins, {pins.simulator}.")
        else:
            print("\nNo simulator installed. In a campaign repository `hfim setup` installs "
                  "the one its template pins; elsewhere name one:")
            print(f"  {install_command('hfim-sim-qemu')}")
        print(f"\nFull install guide: {INSTALL_GUIDE}")
        ok = False
    print("\nready: nothing above needs doing" if ok else
          "\nnot ready: the lines above say what is missing and the command for each")
    return 0 if ok else 1


def _cmd_sim_list(args: argparse.Namespace) -> int:
    """Every simulator package this machine can see, each with what it is."""
    import yaml
    from fim.core.simulator_manifest import SimulatorManifestError, find_manifest, load_manifest
    from fim.install import simulators
    any_found = False
    for name in simulators.names():
        if _machine().package_root(name):
            try:
                paths = [find_manifest(name, None)]
            except SimulatorManifestError:
                paths = []
        else:
            paths = [m for n, _, m in reversed(simulators.registered()) if n == name]
        for path in paths:
            try:
                data = load_manifest(path)
            except (SimulatorManifestError, OSError, yaml.YAMLError):
                continue
            any_found = True
            forms = ", ".join(sorted((data.get("runtime") or {}).keys()))
            print(f"{data['name']}@{data['version']}  backends={','.join(data.get('backends') or [])}  forms={forms}")
            text = " ".join(str(data.get("description") or "").split())
            if text:
                print(f"  {text}")
    if not any_found:
        print("no simulator package is installed. In a campaign repository `hfim setup` "
              "installs the one its template pins; `hfim sim install` lists the ones hfim knows.")
        return 1
    return 0


def _template_entries(online: bool = False):
    """The templates hfim knows by name, from the package index (the
    published one when `online` and it answers, else the built-in copy)."""
    from fim.install import index
    return index.of_kind("template", online)


def _is_remote(url: str) -> bool:
    return "://" in url or url.startswith("git@")


TEMPLATE_PREFIX = "hfim-template-"


def _template_name(template: str) -> str:
    """The repository name of a template named on the command line or in
    hfim.yaml. A short name is that name without `hfim-template-`, for every
    template, in the index or not: one published after this release is
    reached the same way. A URL or a local checkout stays as it is."""
    name = template
    if not (_is_remote(name) or pathlib.Path(name).exists()
            or name.startswith(TEMPLATE_PREFIX)):
        name = TEMPLATE_PREFIX + name
    return name


def _template_url(template: str) -> str:
    """Where a template named on the command line or in hfim.yaml lives."""
    name = _template_name(template)
    # Read the org per call, not at import: tests and mirrors set it.
    org = (os.environ.get("HFIM_TEMPLATE_ORG") or _machine().package_org()).rstrip("/")
    is_url = _is_remote(name) or pathlib.Path(name).exists()
    return name if is_url else f"{org}/{name}.git"


def _clean_git_env() -> dict:
    # A caller can have git's environment set: a pre-commit hook exports
    # GIT_DIR and GIT_INDEX_FILE, and editors do the same. Those would
    # point clone and init at the wrong repository, so drop them.
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("GIT_DIR", "GIT_INDEX", "GIT_WORK_TREE",
                                 "GIT_OBJECT", "GIT_COMMON"))}


TEMPLATE_RECORD = pathlib.Path(".hfim") / "template.yaml"


def _default_folder(template: str) -> str:
    """The folder `hfim init` offers for a template: its short name, so
    `hfim init nezha-c906-qemu` makes ./nezha-c906-qemu."""
    name = _template_name(template).rstrip("/")
    base = name.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    base = base[:-4] if base.endswith(".git") else base
    return (base[len(TEMPLATE_PREFIX):] if base.startswith(TEMPLATE_PREFIX) else base) \
        or "campaigns"


def _template_list(online: bool = False) -> str:
    entries = _template_entries(online)
    width = max((len(e.name) for e in entries), default=0)
    return "\n".join(f"  {e.name:<{width}}  {e.description}" for e in entries)


def _copy_template(template: str, dest: pathlib.Path) -> int:
    """Clone the template into `dest`, detach it, record where it came
    from and make a first commit. Says nothing unless something goes wrong.

    A template is a repository, so the other honest way to start from one is
    a GitHub fork (which keeps an upstream you can pull template fixes from)
    or "use this template" (which does not). This clones and detaches, for
    when you want the files without the web UI."""
    name = _template_name(template)
    url = _template_url(template)
    env = _clean_git_env()
    cloned = subprocess.run(["git", "clone", "-q", "--depth", "1", url, str(dest)],
                            env=env, capture_output=True, text=True)
    if cloned.returncode != 0:
        reason = (cloned.stderr or cloned.stdout).strip().splitlines()
        print(f"could not clone {url}: no such template, or this account cannot read it"
              + (f" ({reason[-1]})" if reason else "") + ".\n"
              f"A template's short name is its repository name without {TEMPLATE_PREFIX}."
              f" The templates hfim knows:\n{_template_list()}", file=sys.stderr)
        return 1
    commit = subprocess.run(["git", "-C", str(dest), "rev-parse", "HEAD"], env=env,
                            capture_output=True, text=True).stdout.strip()
    shutil.rmtree(dest / ".git", ignore_errors=True)
    # Where the copy came from, so `hfim template update` can bring the
    # template's later fixes in without a link to its history.
    record = dest / TEMPLATE_RECORD
    record.parent.mkdir(exist_ok=True)
    record.write_text(f"# Written by hfim init; read by hfim template update.\n"
                      f"template: {name}\nurl: {url}\ncommit: {commit}\n")
    subprocess.run(["git", "init", "-q"], cwd=dest, env=env, capture_output=True)
    # A first commit of the copy as it came: the base `hfim template
    # update` changes are reviewed (git diff) and undone (git checkout)
    # against, and a record of where the repository started.
    message = f"Start from {name} at {commit[:7]}" if commit else f"Start from {name}"
    subprocess.run(["git", "add", "-A"], cwd=dest, env=env, capture_output=True)
    committed = subprocess.run(["git", "commit", "-q", "-m", message],
                               cwd=dest, env=env, capture_output=True, text=True)
    if committed.returncode != 0:
        reason = (committed.stderr or committed.stdout).strip().splitlines()
        print(f"{dest} has no first commit: git could not make one"
              f" ({reason[-1] if reason else 'no reason given'}).\n"
              f"  Set git's user.name and user.email, then in {dest}:\n"
              f"    git add -A && git commit -m \"{message}\"")
    return 0


def _first_campaign(root: pathlib.Path) -> Optional[str]:
    """The campaign file `hfim init` names in its next step, relative to
    the repository. A file another one includes holds shared settings and
    a batch file runs many, so neither is it; of the rest, the shallowest,
    a register or flop campaign first (the shortest run; the RTL templates
    name their flip-flop campaign flop.yaml), then by name."""
    import yaml
    from fim.core.configuration.sources import is_batch_file
    base = root / "campaigns"
    files = sorted(base.rglob("*.yaml"))
    included = set()
    for f in files:
        try:
            data = yaml.safe_load(f.read_text()) or {}
        except (OSError, yaml.YAMLError):
            continue
        names = data.get("include") if isinstance(data, dict) else None
        for name in [names] if isinstance(names, str) else (names or []):
            if isinstance(name, str):
                included.add((f.parent / name).resolve())
    runnable = []
    for f in files:
        try:
            batch = is_batch_file(str(f))
        except Exception:
            batch = False
        if f.resolve() not in included and not batch:
            runnable.append(f)
    if not runnable:
        return None
    best = min(runnable, key=lambda f: (len(f.relative_to(base).parts),
                                        not ("register" in f.stem or "flop" in f.stem),
                                        f.name))
    return best.relative_to(root).as_posix()


def _quiet_doctor(root: pathlib.Path) -> Tuple[int, str]:
    """`hfim doctor` in `root`, its output kept: (exit code, output)."""
    from fim.install.ensure import _into
    log = _machine().hfim_home() / "logs" / "doctor.log"
    here = os.getcwd()
    rc = 1
    try:
        os.chdir(root)
        with _into(log):
            rc = _cmd_doctor(argparse.Namespace(on=None, json=False))
    except Exception as exc:     # doctor must not cost the init
        return 1, f"hfim doctor stopped: {exc}"
    finally:
        os.chdir(here)
    try:
        return rc, log.read_text(errors="replace")
    except OSError:
        return rc, ""


def _cmd_init(args: argparse.Namespace) -> int:
    """`hfim init [TEMPLATE] [FOLDER]`: copy a template, install what it
    pins, check the machine, and print the command to run next.

    With no template, on a terminal, the templates of the package index are
    offered in a picker, then the folder is asked for (Enter takes the
    template's short name). Without a terminal, or with --yes, nothing is
    asked: the template is required and the folder defaults to its short
    name. --no-install only copies."""
    import shlex
    from fim.utils.picker import ask, choose, interactive
    can_ask = interactive() and not getattr(args, "yes", False)
    template = args.template
    if not template:
        if not can_ask:
            print("hfim init needs a template here (nothing can be asked without a "
                  "terminal): hfim init <template> [<folder>]. The templates hfim knows:\n"
                  + _template_list(online=True), file=sys.stderr)
            return 2
        entries = _template_entries(online=True)
        picked = choose("Pick a template (Up/Down to move, Enter to select, Esc to cancel)",
                        [(e.name, e.description) for e in entries], label="Template")
        if picked is None:
            print("Cancelled; nothing was made.")
            return 1
        template = entries[picked].name
    directory = args.directory
    if not directory:
        default = _default_folder(template)
        if can_ask:
            directory = ask("Project folder", default)
            if directory is None:
                print("Cancelled; nothing was made.")
                return 1
        else:
            directory = default
    dest = pathlib.Path(directory).expanduser()
    if dest.exists():
        print(f"{dest} already exists", file=sys.stderr)
        return 1
    if _copy_template(template, dest) != 0:
        return 1

    rc = 0
    failed = False
    if not getattr(args, "no_install", False):
        from fim.install.ensure import ensure
        outcome = ensure(dest)
        if outcome.refusal:
            print(f"{outcome.refusal}\nNothing was installed; `hfim setup` in {directory} "
                  f"installs it after the update.")
            rc, failed = 1, True
        elif outcome.failed:
            rc, failed = 1, True
        else:
            doctor_rc, report = _quiet_doctor(dest)
            if doctor_rc != 0:
                print("hfim doctor found something to fix:")
                for line in report.strip().splitlines():
                    print(f"  {line}")
                rc = 1
    campaign = _first_campaign(dest)
    print("\nNext:")
    print(f"  cd {shlex.quote(str(directory))}")
    if failed:
        print("  hfim setup")
    if campaign:
        print(f"  hfim run {campaign}")
    return rc


# What a campaign repository makes for itself; a template update never
# touches it.
_TEMPLATE_UPDATE_SKIP = ("results/", "golden/", "build/", "logs/", ".git/", ".hfim/")


def _cmd_template_update(args: argparse.Namespace) -> int:
    """Bring a template's changes into a repository hfim init made from it.

    A campaign repository is a copy, not a fork: no shared history, no
    remote. hfim init recorded the template commit it copied, so the
    changes since are a diff between two template commits, applied file
    by file: a file you did not touch takes the template's new version,
    one you changed is merged with git merge-file (conflicts are marked
    and listed), and a file the template removed goes only if you left it
    as it was. Nothing is committed; review with git diff.
    """
    import tempfile

    from fim.install.template import template_record

    root = Path.cwd()
    record = root / TEMPLATE_RECORD
    info = template_record(root)
    if not info.get("url") and (root / "hfim.yaml").is_file():
        from fim.core.configuration.template_pins import template_pins
        pins = template_pins(root)
        tpl = pins.template if pins is not None else None
        if tpl:
            info["template"], info["url"] = tpl, _template_url(tpl)
    if not info.get("url"):
        print("This is not a repository hfim init made from a template "
              "(no .hfim/template.yaml, no template: in hfim.yaml). Run it from "
              "the repository's top directory.")
        return 1
    base = args.base or info.get("commit")
    if not base:
        print(f"This repository records no {info['template']} commit to compare "
              f"against. Pass --base <the commit it was copied from>.")
        return 1

    env = _clean_git_env()
    with tempfile.TemporaryDirectory(prefix="hfim-template-") as tmp:
        tpl = Path(tmp) / "template"
        if subprocess.run(["git", "clone", "-q", info["url"], str(tpl)],
                          env=env).returncode != 0:
            print(f"could not fetch {info['url']}")
            return 1

        def git(*cmd, **kw):
            return subprocess.run(["git", "-C", str(tpl), *cmd], env=env,
                                  capture_output=True, **kw)

        head = git("rev-parse", "HEAD", text=True).stdout.strip()
        if git("cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
            print(f"{info['template']} has no commit {base}; pass --base with one it has.")
            return 1
        if git("rev-parse", base, text=True).stdout.strip() == head:
            print(f"up to date with {info['template']} ({head[:7]})")
            return 0
        # The update is reviewed with git diff and undone with git checkout,
        # which only works when it is the only change since the last commit.
        # Without git there is neither, so it takes --force.
        from fim.remote.snapshot import commit_first
        if not args.dry_run and not (root / ".git").exists() and not getattr(args, "force", False):
            print("This repository has no .git, so the update could neither be reviewed "
                  "with git diff nor undone. Put it under git first, leaving out what hfim "
                  "keeps for this machine alone:\n  git init\n"
                  + "".join(f"  {c}\n" for c in commit_first(root, "Before template update"))
                  + "or pass --force to update it anyway.")
            return 1
        if not args.dry_run and not args.allow_dirty and (root / ".git").exists():
            has_commit = subprocess.run(["git", "-C", str(root), "rev-parse", "-q", "--verify", "HEAD"],
                                        env=env, capture_output=True).returncode == 0
            from fim.remote.snapshot import uncommitted_work
            dirty = uncommitted_work(root)
            if not has_commit or dirty:
                why = ("has no commit yet" if not has_commit
                       else "has changes that are not committed")
                print(f"This repository {why}, so the update could not be told apart "
                      f"from them in git diff, nor undone on its own. Commit first, leaving "
                      f"out what hfim keeps for this machine alone (.hfim/local, "
                      f".hfim/hash-cache.json):\n"
                      + "".join(f"  {c}\n" for c in commit_first(root, "Before template update"))
                      + "or pass --allow-dirty to update anyway.")
                return 1
        changes = git("diff", "--name-status", "--no-renames", base, head,
                      text=True).stdout.split("\n")

        def blob(rev, path):
            r = git("show", f"{rev}:{path}")
            return r.stdout if r.returncode == 0 else None

        updated, merged, conflicts, kept = [], [], [], []
        # With --allow-dirty the update mixes with uncommitted work, and git
        # checkout would undo both. Every file it changes is copied here
        # first, so the user's edits can always be put back.
        backup = (root / ".hfim" / "backup" / time.strftime("%Y%m%d-%H%M%S")
                  if args.allow_dirty and not args.dry_run else None)
        backed_up: List[str] = []

        def keep_copy(path: Path) -> None:
            if backup is None or not path.is_file():
                return
            rel = str(path.relative_to(root))
            target = backup / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            backed_up.append(rel)

        for line in filter(None, changes):
            status, path = line.split("\t", 1)
            if path.startswith(_TEMPLATE_UPDATE_SKIP):
                continue
            ours_p = root / path
            ours = ours_p.read_bytes() if ours_p.is_file() else None
            old = blob(base, path)
            new = blob(head, path) if status != "D" else None
            if ours == new:
                continue
            if new is None:                            # removed by the template
                if ours == old:
                    if not args.dry_run:
                        keep_copy(ours_p)
                        ours_p.unlink()
                    updated.append(f"removed {path}")
                else:
                    kept.append(f"{path} (removed in the template, changed here)")
                continue
            if ours is None or ours == old:            # untouched here: take it
                if ours is None and old is not None:
                    kept.append(f"{path} (changed in the template, deleted here)")
                    continue
                if not args.dry_run:
                    keep_copy(ours_p)
                    ours_p.parent.mkdir(parents=True, exist_ok=True)
                    ours_p.write_bytes(new)
                    src = tpl / path
                    if src.exists():
                        ours_p.chmod(src.stat().st_mode & 0o777)
                updated.append(path)
                continue
            # Changed on both sides: a three-way merge.
            with tempfile.TemporaryDirectory() as m:
                o, b, t = Path(m) / "ours", Path(m) / "base", Path(m) / "theirs"
                o.write_bytes(ours)
                b.write_bytes(old or b"")
                t.write_bytes(new)
                r = subprocess.run(["git", "merge-file", "-p", "-L", "yours",
                                    "-L", "template before", "-L", "template now",
                                    str(o), str(b), str(t)], capture_output=True)
            if r.returncode < 0 or r.returncode > 127 or b"\0" in new:
                if not args.dry_run:
                    ours_p.with_name(ours_p.name + ".template").write_bytes(new)
                conflicts.append(f"{path} (yours kept; the template's is {path}.template)")
                continue
            if not args.dry_run:
                keep_copy(ours_p)
                ours_p.write_bytes(r.stdout)
            (conflicts if r.returncode else merged).append(path)

        verb = "would be" if args.dry_run else ""
        print(f"{info['template']}: {base[:7]} -> {head[:7]}")
        for title, items in (("updated", updated), ("merged with your changes", merged),
                             ("CONFLICTS, edit the marked lines", conflicts),
                             ("left as they are", kept)):
            if items:
                print(f"{verb + ' ' if verb else ''}{title}:")
                for i in items:
                    print(f"  {i}")
        if not (updated or merged or conflicts or kept):
            print("nothing in this repository needed a change")
        if not args.dry_run:
            # The name and URL the template has now, not the ones recorded
            # before a rename.
            try:
                from fim.core.configuration.sources import read_yaml
                now = (read_yaml(str(tpl / "hfim.yaml")) or {}).get("template")
            except Exception:
                now = None
            name = str(now or info["template"])
            url = _template_url(name) if _is_remote(str(info["url"])) else info["url"]
            record.parent.mkdir(exist_ok=True)
            record.write_text(f"# Written by hfim init; read by hfim template update.\n"
                              f"template: {name}\nurl: {url}\n"
                              f"commit: {head}\n")
            if backed_up:
                print(f"your files as they were before the update are in "
                      f"{backup.relative_to(root)}/; put one back with "
                      f"cp {backup.relative_to(root)}/<file> <file>")
            print("Nothing was committed: review with `git diff`, then commit "
                  "(or undo a file with `git checkout -- <file>`).")
        return 1 if conflicts else 0


def _store(args: argparse.Namespace):
    from fim.core.results_store import ResultsStoreError, open_store, store_from_config
    if args.store:
        return open_store(args.store)
    import yaml
    from fim.core.artifacts.adapters.config import repository_root
    from fim.core.configuration.sources import read_yaml
    cfg = {}
    if getattr(args, "campaign", None):
        # The campaign as resolved: its results_store, through the one
        # reader of configuration.
        from fim.utils.config import load_config
        cfg = load_config(args.campaign)
    anchor = Path(args.campaign) if getattr(args, "campaign", None) else Path.cwd() / "hfim.yaml"
    manifest = repository_root(anchor) / "hfim.yaml"
    template = {}
    if manifest.is_file():
        try:
            template = read_yaml(str(manifest)) or {}
        except yaml.YAMLError:
            template = {}
    store = store_from_config(cfg, template if isinstance(template, dict) else {})
    if store is None:
        raise ResultsStoreError(
            "no results store: pass --store <uri>, set results_store in the "
            "campaign or in hfim.yaml, or export HFIM_RESULTS_STORE")
    return store


def _cmd_results(args: argparse.Namespace) -> int:
    from fim.core.results_store import ResultsStoreError
    try:
        store = _store(args)
        if args.results_command == "push":
            print(store.put(args.campaign_id, args.path))
        elif args.results_command == "fetch":
            print(store.get(args.campaign_id, args.dest))
        elif args.results_command == "url":
            if not store.exists(args.campaign_id):
                print(f"{args.campaign_id} is not in {store.uri}", file=sys.stderr)
                return 1
            print(store.url(args.campaign_id))
    except ResultsStoreError as exc:
        print(f"results: {exc}", file=sys.stderr)
        return 1
    return 0


def _benchmark_elf(benchmark: str, elf_path: Optional[str] = None,
                   arch: Optional[str] = None,
                   backend: Optional[str] = None,
                   root: Optional[Path] = None) -> Optional[Path]:
    """The built ELF for a benchmark, or None when it has not been built.

    Mirrors base_campaign._resolve_elf_path, including its precedence: an
    explicit elf_path wins over the conventional location. Resolving this
    differently from the campaign means measuring staleness against a
    file the campaign never runs, and returning None silently disables
    the check for every config that names its ELF outright.
    """
    import glob
    if elf_path:
        p = Path(elf_path)
        return p if p.is_file() else None
    base = Path(root) if root else Path.cwd()
    legacy = base / "build" / benchmark / "bin" / f"{benchmark}.elf"
    if legacy.is_file():
        return legacy
    sdk_dir = base / "benchmarks" / benchmark / "build"
    hits = sorted(glob.glob(str(sdk_dir / f"{benchmark}_*.elf"))) if sdk_dir.is_dir() else []
    from fim.utils.config import pick_benchmark_elf
    picked = pick_benchmark_elf(benchmark, hits, arch, backend)
    return Path(picked) if picked else None


def _print_configuration(campaign: str) -> None:
    """--explain: every Setting's value and where it came from."""
    from fim.core.configuration.resolver import explain as _explain
    from fim.utils.config import ConfigError, load_config
    try:
        config = load_config(campaign)
    except ConfigError as e:
        print(f"configuration: {e}")
        return
    print(f"configuration {config.digest}:")
    for line in _explain(config):
        print(f"  {line}")


def _plan_service(campaign: str, explain: bool):
    """The Staleness service for a campaign file, or None when the file
    cannot be read as a campaign (run_campaign then says why, better)."""
    from fim.core.artifacts.adapters import service_for
    try:
        return service_for(campaign, persist_cache=not explain)
    except Exception:
        return None


def _print_plan(benchmark: str, plan) -> None:
    for action in plan.actions:
        print(f"{benchmark}: {action.line()}", flush=True)


def _included_by(campaign: str) -> Optional[str]:
    """When a file other campaigns include is run on its own (a shared
    piece need not be a campaign), the line naming what to run."""
    from fim.core.artifacts.adapters.config import repository_root
    from fim.core.configuration.includes import display, includers_of
    root = repository_root(Path(campaign))
    if root is None:
        return None
    users = includers_of(root, Path(campaign))
    if not users:
        return None
    names = ", ".join(display(u, root) for u in users)
    return (f"{display(Path(campaign), root)} is a file other campaigns include ({names}), "
            f"not a campaign of its own: run one of those.")


# The plan actions `hfim golden --config` carries out: the Golden and the
# children measured with it (Checkpoint, stack Envelope).
GOLDEN_ACTIONS = ("measure_golden", "take_checkpoint", "measure_envelope")


def _prepare_campaign(campaign: str, build: bool, golden: bool,
                      allow_stale: bool = False, explain: bool = False,
                      build_only: bool = False, resolved_path: Optional[str] = None) -> int:
    """Build the benchmark, measure its Golden and take its Checkpoint when
    the Staleness service says they are due, and only then.

    A campaign is measured against a Golden of the same program, the same
    Execution Setup and the same simulator. The service compares the
    Input Records of what exists with what this campaign needs and returns
    the Preparation Plan; this function acts on it, one printed reason per
    action. --explain prints the plan and changes nothing. `build_only`
    acts on the build and leaves the Golden and the Checkpoint alone (the
    `build` Submission of a Server).
    """
    from fim.core.artifacts import PlanRequest
    from fim.utils.config import ConfigError, load_config

    from fim.campaigns.campaign_view import campaign_spec
    try:
        spec = campaign_spec(load_config(campaign))
    except ConfigError as e:
        shared = _included_by(campaign)
        if shared:
            print(shared, flush=True)
        if explain:
            print(f"configuration: {e}")
            return 1
        return 0  # run_campaign reports a bad config better than this can
    benchmark = spec.benchmark
    if not isinstance(benchmark, str) or not benchmark:
        return 0

    request = PlanRequest(Path(campaign), allow_build=build, allow_golden=golden,
                          allow_stale=allow_stale)
    svc = _plan_service(campaign, explain)
    if svc is None:
        return 0
    try:
        plan = svc.plan(request)
    except Exception as e:
        print(f"{benchmark}: cannot plan this campaign: {e}")
        return 0 if not explain else 1

    if explain:
        import json as _json
        _print_configuration(campaign)
        _print_plan(benchmark, plan)
        print(_json.dumps(plan.to_dict(), indent=2))
        return 0

    # Each round acts on the first action that makes something, then plans
    # again: a new Build changes the Golden key, a new Golden the
    # Checkpoint and Envelope keys. Five rounds cover build, golden,
    # checkpoint, envelope.
    for _ in range(5):
        _print_plan(benchmark, plan)
        if plan.refused:
            print(f"{benchmark}: nothing was run. `hfim run {campaign} --explain` "
                  f"shows the plan; --allow-stale runs against what exists.")
            return 1
        acted = False
        for action in plan.actions:
            if build_only and action.kind in GOLDEN_ACTIONS:
                continue
            if action.adopt:
                _publish_build_record(svc, request)
            if action.kind == "build":
                from fim.core.configuration.sources import repository_root
                rc = _build_local(argparse.Namespace(
                    benchmark=str(repository_root(campaign) / "benchmarks" / benchmark),
                    rest=_build_arguments(svc, request),
                    env=_build_environment(svc, request),
                    image=_build_image(svc, request)))
                if rc != 0:
                    print(f"{benchmark}: the build failed (exit {rc}), so nothing was run. "
                          f"Its output is above; fix it and run again.")
                    return rc
                _publish_build_record(svc, request)
                acted = True
                break
            if action.kind in GOLDEN_ACTIONS:
                rest = ["--config", campaign]
                if resolved_path:
                    rest += ["--resolved", resolved_path]
                backend = spec.simulator_backend
                if isinstance(backend, str) and backend.startswith("gem5"):
                    rest += ["--backend", "gem5"]
                elif backend in ("hardware", "ovp", "rtl"):
                    rest += ["--backend", backend]
                rc = _golden_local(argparse.Namespace(benchmark=benchmark, rest=rest,
                                                      no_build=True))
                if rc != 0:
                    return rc
                acted = True
                break
        svc.hasher.save()
        if not acted:
            return 0
        svc = _plan_service(campaign, explain) or svc
        plan = svc.plan(request)
    print(f"{benchmark}: the plan did not settle after building and measuring; "
          f"`hfim run {campaign} --explain` shows what still differs.")
    return 1


def _injection_count(loaded: dict) -> int:
    """The injections a campaign plans: the faultlist's rows for a replay,
    else num_injections (what run_single_index fans out over)."""
    from fim.campaigns.fault_plan import fault_plan
    csv_path = fault_plan(loaded).faultlist_csv
    if csv_path:
        try:
            with open(str(csv_path)) as fh:
                rows = [line for line in fh.read().splitlines() if line.strip()]
            return max(0, len(rows) - 1)
        except OSError:
            pass
    from fim.campaigns.campaign_view import campaign_spec
    return int(campaign_spec(loaded).num_injections or 0)


def _cmd_prepare(args: argparse.Namespace) -> int:
    """`hfim prepare <campaign> [--json]`: the Preparation of one campaign.

    Plans with the Staleness service, acts on the plan (build, Golden,
    Checkpoint), then reports the Record Keys an injection must run against,
    the planned injection count and the Harts per Injection. The Server
    Infrastructure calls it for every campaign of a Submission, so every
    build and Golden decision on a Server is the one the Staleness service
    makes. With HFIM_WORKSPACE set (a Run Tree), Builds and Goldens
    are shared by Record Key in the Workspace.

    --json prints one JSON object on stdout and everything else (the plan
    lines, the build's own output) on stderr.
    """
    import json as _json

    campaign = args.campaign
    real_stdout = None
    if args.json:
        # Before any import: importing the campaign layer starts the console
        # log, and its first line would land on stdout.
        sys.stdout.flush()
        real_stdout = os.dup(1)
        os.dup2(2, 1)
    report = {"campaign": campaign, "ok": False}
    rc = 1
    try:
        from fim.core.artifacts import PlanRequest
        from fim.core.artifacts.workspace import workspace_root

        from fim.utils.config import ConfigError, load_config
        try:
            loaded = load_config(campaign)
        except ConfigError as e:
            print(f"{campaign}: {e}")
            report["error"] = str(e)
            return 1
        from fim.utils.board import harts_per_injection
        from fim.campaigns.campaign_view import campaign_spec
        report.update({"benchmark": campaign_spec(loaded).benchmark,
                       "injections": _injection_count(loaded),
                       "harts": harts_per_injection(loaded)})
        request = PlanRequest(Path(campaign))
        svc = _plan_service(campaign, False)
        if svc is None:
            report["error"] = "cannot read the campaign"
            return 1
        workspace = workspace_root()
        store = svc.store if workspace is not None else None
        lock = store.preparing() if store is not None else contextlib.nullcontext()
        with lock:
            if store is not None:
                lc = svc.loader.load(request.campaign)
                target = svc.program.build_target(lc)
                build = svc.record("build", request)
                if store.link_build(target, build.key, svc.outputs.build_dir(lc)):
                    print(f"{lc.benchmark}: the Workspace keeps build {build.key}; "
                          f"copied it into this Run Tree")
            build_only = getattr(args, "build_only", False)
            rc = _prepare_campaign(campaign, build=not args.no_build,
                                   golden=not args.no_golden, allow_stale=args.allow_stale,
                                   build_only=build_only)
            svc = _plan_service(campaign, False) or svc
            if rc == 0 and store is not None:
                lc = svc.loader.load(request.campaign)
                target = svc.program.build_target(lc)
                build_dir = svc.outputs.build_dir(lc)
                record = svc.store.build_record(build_dir, target)
                if record is not None:
                    svc.store.keep_build(build_dir, target, record)
        keys = {}
        for kind in ("build", "golden", "checkpoint"):
            try:
                keys[kind] = svc.record(kind, request).key
            except Exception:
                keys[kind] = None
        plan = svc.plan(PlanRequest(Path(campaign), allow_build=False, allow_golden=False,
                                    allow_stale=args.allow_stale))
        report.update({"ok": rc == 0, "exit_code": rc, "keys": keys,
                       "plan": plan.to_dict()})
        return rc
    finally:
        if real_stdout is not None:
            sys.stdout.flush()
            os.dup2(real_stdout, 1)
            os.close(real_stdout)
            print(_json.dumps(report, sort_keys=True, default=str), flush=True)


def _build_arguments(svc, request) -> List[str]:
    """What the Build of this campaign runs with after the benchmark path:
    the arch, the target and the Build Settings, the same list the Build
    Record names as its command (fim.core.artifacts.adapters.sdk)."""
    lc = svc.loader.load(request.campaign)
    return list(svc.program.build_arguments(lc))


def _build_image(svc, request):
    """The simulator image the Build runs in: the docker form of the pinned
    package, when that package declares the compiler."""
    lc = svc.loader.load(request.campaign)
    return svc.program.build_image(lc)


def _build_environment(svc, request):
    """The environment that Build runs in (fim.core.artifacts.adapters.sdk:
    without the variables build.sh would read over its arguments)."""
    lc = svc.loader.load(request.campaign)
    return svc.program.build_environment(lc)


def _publish_build_record(svc, request) -> None:
    """The Build Record, written beside the Build it describes."""
    lc = svc.loader.load(request.campaign)
    svc.store.publish_build_record(svc.outputs.build_dir(lc),
                                   svc.program.build_target(lc),
                                   svc.record("build", request))


def _run_batch(batch_path: str, rest: List[str],
               build: bool, golden: bool,
               explain: bool = False, allow_stale: bool = False) -> int:
    """Run every campaign a batch file describes, in order. With `explain`,
    explain each one and run none.

    Each entry is written out as an ordinary campaign file and run through
    the same path a single campaign takes, so nothing downstream has to know
    a batch was involved. They run one after another rather than in
    parallel: this is the local path, and a machine running a batch inline
    is already sharing one simulator, one set of ports and one disk.
    A Server is where a sweep gets spread across workers.

    A failing entry does not stop the ones after it. Half a sweep is worth
    more than none, and the exit code still reports that something failed.
    """
    import tempfile

    import yaml as _yaml

    from fim.utils.config import batch_entry_label, expand_batch, name_batch_entries

    from fim.core.configuration.sources import read_yaml
    raw = read_yaml(str(batch_path)) or {}
    base = Path(batch_path).resolve().parent
    # Include paths are made absolute against the batch file,
    # so an entry's campaign file includes the same files wherever it is.
    entries = expand_batch(raw, str(base))
    stem = Path(batch_path).stem
    print(f"{stem}: {len(entries)} campaigns")

    failed = []
    with tempfile.TemporaryDirectory(prefix="hfim_batch_") as tmp:
        name_batch_entries(entries, stem)
        for i, entry in enumerate(entries, 1):
            # Written beside the batch file so relative paths inside it
            # (benchmarks/, golden/, results/) resolve the way they would
            # for a campaign the user wrote there by hand.
            path = base / f".hfim-batch-{stem}-{i}.yaml"
            try:
                path.write_text(_yaml.safe_dump(entry, sort_keys=False))
                label, extra = batch_entry_label(entry)
                print(f"\n── [{i}/{len(entries)}] {label}"
                      f"{' ' + str(extra) if extra else ''}")
                try:
                    rc = _cmd_run(argparse.Namespace(
                        campaign=str(path), rest=list(rest),
                        no_build=not build, no_golden=not golden, local=True,
                        explain=explain, allow_stale=allow_stale))
                except SystemExit as exit_:
                    # run_campaign exits the process when it finishes, which
                    # is right for one campaign and would end the batch after
                    # its first entry.
                    rc = exit_.code if isinstance(exit_.code, int) else 0
                if rc != 0:
                    failed.append(i)
            finally:
                path.unlink(missing_ok=True)
        _ = tmp

    if failed:
        print(f"\n{len(failed)} of {len(entries)} campaigns failed: "
              f"{', '.join(str(i) for i in failed)}")
        return 1
    print(f"\nbatch complete: {len(entries)} campaigns")
    return 0


def _take_location_flags(args: argparse.Namespace, rest: List[str]) -> List[str]:
    """--on NAME, --local, --detach and --no-fetch, wherever REMAINDER put
    them, onto the namespace; the rest is returned without them."""
    out: List[str] = []
    it = iter(rest)
    for a in it:
        if a == "--on":
            args.on = next(it, None)
        elif a.startswith("--on="):
            args.on = a.split("=", 1)[1]
        elif a in ("--local", "--detach", "--no-fetch"):
            setattr(args, a[2:].replace("-", "_"), True)
        else:
            out.append(a)
    return out


_HERE = object()


def _location(args: argparse.Namespace, anchor: Path):
    """The Campaign Machine of `hfim build` and `hfim golden`, with the
    precedence of `hfim run`: `_HERE` for this machine,
    the Server name otherwise, None after a printed refusal."""
    from fim.remote.location import LocationError, resolve, servers_path
    from fim.core.artifacts.adapters.config import repository_root
    try:
        choice = resolve(on=getattr(args, "on", None), local=getattr(args, "local", False),
                         repo=repository_root(anchor), servers_file=servers_path())
    except LocationError as e:
        print(f"hfim: {e}")
        return None
    if getattr(args, "explain", False):
        print(choice.line())
    return _HERE if choice.is_local else choice.machine


def _cmd_run(args: argparse.Namespace) -> int:
    # REMAINDER swallows anything after the campaign path, these flags
    # included, so they have to be taken back out of it: declared on the
    # parser and documented, they never reached this function.
    rest = _take_location_flags(args, list(args.rest))
    no_build = args.no_build or "--no-build" in rest
    no_golden = args.no_golden or "--no-golden" in rest
    explain = getattr(args, "explain", False) or "--explain" in rest
    allow_stale = getattr(args, "allow_stale", False) or "--allow-stale" in rest
    no_install = getattr(args, "no_install", False) or "--no-install" in rest
    args.rest = [a for a in rest if a not in ("--no-build", "--no-golden", "--explain",
                                              "--allow-stale", "--no-install")]

    # The Campaign Machine: a flag, HFIM_ON, the repository's
    # .hfim/local/server, the user default, else this machine. Only a Server
    # choice leaves the local path below, which is otherwise unchanged.
    from fim.remote.location import LocationError, resolve, servers_path
    from fim.core.artifacts.adapters.config import repository_root
    try:
        choice = resolve(on=getattr(args, "on", None), local=getattr(args, "local", False),
                         repo=repository_root(Path(args.campaign)), servers_file=servers_path())
    except LocationError as e:
        print(f"hfim: {e}")
        return 2
    if explain:
        print(choice.line())
    # The template moved since this copy: said in one line from what `hfim
    # doctor` found less than a day ago. Never the network, never the exit
    # code.
    from fim.install.template import run_notice
    notice = run_notice(Path(args.campaign))
    if notice:
        print(notice, flush=True)
    if not choice.is_local:
        from fim.remote.commands import run_remote
        return run_remote(choice.machine, args.campaign, args.rest, no_build=no_build,
                          no_golden=no_golden, allow_stale=allow_stale,
                          detach=getattr(args, "detach", False),
                          no_fetch=getattr(args, "no_fetch", False), explain=explain)
    if getattr(args, "detach", False) or getattr(args, "no_fetch", False):
        print("hfim: --detach and --no-fetch apply to a run on a Server; this one runs here")
        return 2
    if _core_refused(Path(args.campaign)):
        return 1
    # What the template pins and this machine lacks, installed first, one
    # line each, as the benchmark and the golden run are built on demand.
    # A Server's packages are `hfim server install`'s, never a run's.
    if not explain and not no_install and not _on_server_host():
        from fim.install.ensure import ensure
        if not ensure(Path(args.campaign).resolve().parent).ok:
            print("hfim: not run: a package the template pins is not installed. "
                  "`hfim setup` says why and tries again.", flush=True)
            return 1

    # A batch file describes several campaigns. Validating it as one reports
    # every key inside the entries as missing, which reads as though the
    # file were empty.
    from fim.core.configuration.sources import is_batch_file
    if is_batch_file(args.campaign):
        # --explain and --allow-stale reach every entry: dropped here, an
        # explain of a batch ran the whole sweep instead.
        return _run_batch(args.campaign, args.rest,
                          build=not no_build, golden=not no_golden,
                          explain=explain, allow_stale=allow_stale)

    # One resolution for the whole run: written beside the
    # repository's other local state, pinned in this process, and handed to
    # the golden run and the campaign runner, so an edit of the campaign
    # file after this point reaches none of them.
    try:
        resolved_path = None if explain else _resolve_for_run(args.campaign, args.rest)
    except _RunRefused as e:
        print(f"hfim: {e}", flush=True)
        return 1
    rc = _prepare_campaign(args.campaign,
                           build=not no_build,
                           golden=not no_golden,
                           allow_stale=allow_stale,
                           explain=explain,
                           resolved_path=resolved_path)
    if rc != 0 or explain:
        return rc
    from fim.scripts.run_campaign import main as run_campaign_main
    extra = ["--allow-stale"] if allow_stale else []
    if resolved_path:
        extra += ["--resolved", resolved_path]
    sys.argv = ["run_campaign", args.campaign, *args.rest, *extra]
    return run_campaign_main() or 0


class _RunRefused(Exception):
    """A run that stops before anything is built, with the one line why."""


def _resolve_for_run(campaign: str, rest: List[str]) -> Optional[str]:
    """Resolve `campaign` once with the run's Command Options, write the
    resolution to <repository>/.hfim/local/resolved/ and pin it. None when
    the campaign does not resolve (run_campaign then reports why). Raises
    _RunRefused when the pinned QEMU lacks the CPU the run asks for."""
    from fim.core.artifacts.adapters.config import repository_root
    from fim.core.configuration.resolver import pin, resolve, write_resolved
    from fim.utils.config import ConfigError
    options = {}
    if "--workers" in rest:
        i = rest.index("--workers")
        try:
            options["num_workers"] = int(rest[i + 1])
        except (IndexError, ValueError):
            pass
    try:
        config = resolve(campaign, options)
    except ConfigError:
        return None
    root = repository_root(Path(campaign))
    path = root / ".hfim" / "local" / "resolved" / (
        f"{Path(campaign).stem}-{config.digest.split(':')[-1][:16]}.json")
    write_resolved(config, campaign, str(path))
    pin(campaign, config)
    for line in _what_runs(config):
        print(line, flush=True)
    refused = _cpu_refusal(config)
    if refused:
        raise _RunRefused(refused)
    return str(path)


def _docker_form_packages() -> List[str]:
    """The installed simulator packages that run in their docker form on
    this machine, by the campaign's own rule (simulator_form)."""
    from fim.core.simulator_manifest import (SimulatorManifestError, find_manifest,
                                             load_manifest, simulator_form)
    from fim.install import simulators
    found = []
    for name in simulators.names():
        try:
            data = load_manifest(find_manifest(name, None))
        except SimulatorManifestError:
            continue
        if simulator_form(name, data, {})[0] == "docker":
            found.append(name)
    return found


def _cpu_refusal(config) -> Optional[str]:
    """The check the golden run and the campaign make before QEMU boots,
    made before anything is built: a campaign whose pinned QEMU lacks the
    CPU the board or the campaign asks for stops here, once, instead of
    after a full build. None when it may run, or
    when the package is not installed (the run says so already)."""
    from fim import __version__
    from fim.campaigns.campaign_view import campaign_spec
    from fim.core.qemu_launch import cpu_origin, default_machine_cpu, qemu_launch
    from fim.core.simulator_manifest import (SimulatorManifestError, check_cpu,
                                             resolve_simulator)
    spec = campaign_spec(config)
    if not spec.simulator or spec.backend != "qemu" or spec.firmware_path:
        return None
    try:
        sim = resolve_simulator(config, __version__)
    except SimulatorManifestError:
        return None
    if not sim.drives("qemu"):
        return None
    arch, machine, cpu = default_machine_cpu({"name": str(spec.arch or "riscv64")}, sim.archs)
    try:
        check_cpu(sim, arch, qemu_launch(config, machine, cpu).cpu, cpu_origin(config),
                  spec.template_simulator)
    except SimulatorManifestError as e:
        return str(e)
    return None


def _what_runs(config) -> List[str]:
    """What this run boots, and who chose it, before anything is built:
    the simulator package with its description and whether
    the template or the campaign pinned it; the QEMU machine and CPU and
    whether the campaign, the board or the package asked for them; on gem5,
    the CPU, its clock, the caches and the memory, each with who chose it."""
    from fim import __version__
    from fim.campaigns.campaign_view import campaign_spec
    from fim.core.qemu_launch import cpu_origin, default_machine_cpu, qemu_launch
    from fim.core.simulator_manifest import SimulatorManifestError, resolve_simulator
    spec = campaign_spec(config)
    spec_key = "simulator"
    if spec.backend == "hardware":
        probe = spec.probe
        return [f"hardware: the board, through the probe {probe}" if probe
                else "hardware: the board, through a probe server started by hand"]
    if not spec.simulator:
        name = "QEMU" if spec.backend == "qemu" else spec.backend
        return [f"simulator: none pinned; the {name} of the toolchain configuration runs"]
    from fim.core.configuration.resolver import origin_of
    origin = origin_of(config, spec_key)
    by_template = origin is not None and origin.source == "template manifest"
    chosen = "pinned by the template's hfim.yaml" if by_template else "pinned by the campaign"
    try:
        sim = resolve_simulator(config, __version__)
    except SimulatorManifestError:
        # The template's pin comes with the rest of what the template pins
        # (after `hfim template update`, a new hfim-sdk range as well), and
        # `hfim setup` installs all of it.
        from fim.core.simulator_manifest import (canonical_ref, install_command,
                                                 parse_package_ref)
        same = canonical_ref(str(spec.simulator)) == canonical_ref(spec.template_simulator)
        try:
            fix = ("hfim setup" if by_template or same
                   else install_command(*parse_package_ref(str(spec.simulator))))
        except SimulatorManifestError as e:
            return [f"simulator: {spec.simulator}, {chosen}: {e}"]
        return [f"simulator: {spec.simulator}, {chosen}, is not installed here: `{fix}`"]
    lines = [f"simulator: {sim.name}@{sim.version} ({sim.form}), {chosen}"
             + (f": {sim.description}" if sim.description else "")]
    if spec.backend == "qemu" and sim.drives("qemu"):
        arch = str(spec.arch or "riscv64")
        _, machine, cpu = default_machine_cpu({"name": arch}, sim.archs)
        view = qemu_launch(config, machine, cpu)
        if spec.firmware_path:
            lines.append(f"machine: {view.machine}, its own CPUs (firmware boot)")
        else:
            lines.append(f"machine: {view.machine}, cpu {view.cpu} "
                         f"(asked for by {cpu_origin(config)})")
    elif spec.backend.startswith("gem5") and sim.drives(spec.backend):
        from fim.core.gem5_launch import gem5_launch, machine_text
        try:
            launch = gem5_launch(config, sim)
        except SimulatorManifestError as e:
            # The campaign stops on it with the same words; say it first.
            return lines + [f"machine: {e}"]
        lines.append(f"machine: {machine_text(launch, config)}")
    return lines


def _golden_root_dir() -> Path:
    """The campaign repository `hfim golden list|prune` and `hfim doctor`
    look at: the directory with hfim.yaml, from here upwards."""
    from fim.core.artifacts.adapters import repository_root
    return repository_root(Path.cwd() / "hfim.yaml")


def _print_unresolved(inv) -> None:
    """One note per (benchmark, reason): which campaigns this machine could
    not key, and that their benchmark's Goldens are kept for them."""
    groups = {}
    for label, bench, reason in inv.unresolved:
        reason = (reason.split(": looked at", 1)[0].splitlines() or [""])[0]
        if len(reason) > 120:
            reason = reason[:117] + "..."
        groups.setdefault((bench, reason), []).append(label)
    for (bench, reason), labels in groups.items():
        what = f"benchmark {bench}" if bench else "every benchmark"
        print(f"  note: {', '.join(labels)} cannot be resolved here ({reason}); "
              f"the Goldens of {what} count as used")


def _cmd_golden_list(rest: List[str]) -> int:
    """Each Golden with its size, the campaigns that use it and the last
    use. Reads only. With --on NAME: the Goldens of this
    repository's Workspace on that Server."""
    p = argparse.ArgumentParser(prog="hfim golden list")
    p.add_argument("--on", metavar="NAME",
                   help="list the Goldens of this repository on that Server instead")
    a = p.parse_args(rest)
    if a.on:
        from fim.remote.commands import golden_list_remote
        return golden_list_remote(a.on)
    from fim.core.artifacts.retention import human, inventory
    root = _golden_root_dir()
    inv = inventory(root)
    if not inv.entries:
        print(f"no Goldens under {root / 'golden'}/")
        _print_unresolved(inv)
        return 0
    current = None
    for e in sorted(inv.entries,
                    key=lambda e: (e.benchmark, e.legacy, e.superseded is not None, e.name)):
        if e.benchmark != current:
            current = e.benchmark
            print(f"{e.benchmark}:")
        used = ", ".join(e.campaigns) if e.campaigns else "none"
        last = e.last_use
        when = f"{last.at} ({last.label}, {len(e.results)} result(s))" if last else "never"
        if e.superseded is not None:
            print(f"  {e.name:<16}  {human(e.size):>9}  superseded, record version "
                  f"{e.superseded}, never reused  last use: {when}")
            continue
        if e.legacy:
            note = ("flat layout of an older core" if e.name == "legacy"
                    else "no Input Record")
            print(f"  {e.name:<16}  {human(e.size):>9}  legacy, {note}, never reused")
            continue
        print(f"  {e.name:<16}  {human(e.size):>9}  campaigns: {used}  last use: {when}")
    print(f"total {human(inv.total_size)} in {len(inv.entries)} Golden(s)")
    superseded = [e for e in inv.entries if e.superseded is not None]
    if superseded:
        print(f"  note: {len(superseded)} Golden(s) are superseded: an older core keyed them, "
              f"this one measures each Golden once more; `hfim golden prune` removes them "
              f"and the results compared against them keep their Provenance")
    _print_unresolved(inv)
    return 0


def _cmd_golden_prune(rest: List[str]) -> int:
    """Remove Goldens on request: the named ones, or the ones nothing uses.
    A dry run unless --yes."""
    from fim.core.artifacts.retention import human, inventory, plan_prune, remove_golden
    p = argparse.ArgumentParser(
        prog="hfim golden prune",
        description="Remove Goldens. Without names: every keyed Golden no current "
                    "campaign uses and no result names, and every superseded Golden "
                    "(keyed by an older core). Says what it would remove "
                    "until --yes is given.")
    p.add_argument("names", nargs="*",
                   help="Goldens to remove: <key> or <benchmark>/<key> "
                        "(<benchmark>/legacy for the flat layout)")
    p.add_argument("--yes", action="store_true", help="remove them (default: a dry run)")
    p.add_argument("--force", action="store_true",
                   help="with names: remove them even when a campaign or a result uses them")
    a = p.parse_args(rest)
    if a.force and not a.names:
        print("--force needs the Goldens named: it never applies to the unused sweep")
        return 2
    root = _golden_root_dir()
    inv = inventory(root)
    plan = plan_prune(inv, a.names, force=a.force)
    _print_unresolved(inv)
    for name in plan.unknown:
        print(f"  no Golden named {name} (`hfim golden list` shows them)")
    for name, found in plan.ambiguous:
        print(f"  {name} names {len(found)} Goldens: "
              f"{', '.join(e.ref for e in found)}; name one as <benchmark>/<key>")
    for entry, reasons in plan.kept:
        print(f"  keep {entry.ref}: {'; '.join(reasons)}")
    verb = "remove" if a.yes else "would remove"
    for entry in plan.remove:
        if entry.superseded is not None:
            why = f"  (superseded, record version {entry.superseded})"
        elif entry.protected_by():
            why = "  (forced: " + "; ".join(entry.protected_by()) + ")"
        else:
            why = ""
        print(f"  {verb} {entry.ref}  {human(entry.size)}{why}")
    if not plan.remove:
        print("nothing to remove")
        return 1 if (plan.unknown or plan.ambiguous) else 0
    if not a.yes:
        print(f"dry run: {human(plan.freed)} in {len(plan.remove)} Golden(s). "
              f"Run again with --yes to remove them.")
        return 1 if (plan.unknown or plan.ambiguous) else 0
    for entry in plan.remove:
        remove_golden(entry)
    print(f"removed {len(plan.remove)} Golden(s), {human(plan.freed)}")
    return 1 if (plan.unknown or plan.ambiguous) else 0


_GOLDEN_VERBS = {"list": _cmd_golden_list, "prune": _cmd_golden_prune}


def _cmd_golden(args: argparse.Namespace) -> int:
    # `hfim golden list|prune` share the verb with the golden run, whose
    # positional is a benchmark name; those two words are taken.
    if args.benchmark in _GOLDEN_VERBS:
        rest = list(args.rest)
        if getattr(args, "on", None):
            rest = ["--on", args.on] + rest
        return _GOLDEN_VERBS[args.benchmark](rest)
    # Here or on the Server the Location Choice names. On a
    # Server the Golden stays there: it belongs to the Simulator Install
    # that measured it.
    rest = _take_location_flags(args, list(args.rest))
    machine = _location(args, Path.cwd() / "hfim.yaml")
    if machine is None:
        return 2
    if machine is not _HERE:
        from fim.remote.commands import build_or_golden_remote
        return build_or_golden_remote(machine, "golden", args.benchmark, rest,
                                      no_build=getattr(args, "no_build", False)
                                      or "--no-build" in rest,
                                      detach=getattr(args, "detach", False))
    if getattr(args, "detach", False) or getattr(args, "no_fetch", False):
        print("hfim: --detach and --no-fetch apply on a Server; this golden runs here")
        return 2
    config = next((rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "--config"), None)
    if _core_refused(Path(config) if config else Path.cwd()):
        return 1
    args.rest = rest
    return _golden_local(args)


def _golden_local(args: argparse.Namespace) -> int:
    # REMAINDER swallows everything after the benchmark name, including
    # flags this parser declares, so a declared flag has to be taken back
    # out of it rather than read off the namespace.
    rest = list(args.rest)
    no_build = getattr(args, "no_build", False)
    if "--no-build" in rest:
        rest.remove("--no-build")
        no_build = True
    args.rest = rest

    # A batch names several campaigns, so there is no single configuration
    # to take a golden against. Saying so beats letting the golden runner
    # report the keys inside the entries as missing.
    spec: dict = {}
    for i, arg in enumerate(rest):
        if arg == "--config" and i + 1 < len(rest):
            from fim.core.configuration.sources import is_batch_file
            from fim.utils.config import ConfigError, load_config
            if is_batch_file(rest[i + 1]):
                print(f"{rest[i + 1]} is a batch file: it describes "
                      f"several campaigns, not one golden run.")
                print(f"  hfim run {rest[i + 1]}"
                      f"        # takes each entry's golden as it goes")
                return 2
            try:
                spec = load_config(rest[i + 1])
            except ConfigError:
                spec = {}
            break

    # The config's own elf_path decides where the ELF is, exactly as it
    # does for the campaign; without it a template that builds its ELF
    # outside benchmarks/ was sent to the SDK build on every golden.
    if not isinstance(spec, dict):
        spec = {}
    from fim.campaigns.campaign_view import campaign_spec
    golden_spec = campaign_spec(spec)
    if not no_build and _benchmark_elf(
            args.benchmark, golden_spec.elf_path, golden_spec.arch,
            golden_spec.simulator_backend, getattr(spec, "root", None)) is None:
        print(f"{args.benchmark}: no ELF yet, building")
        config = next((rest[i + 1] for i, a in enumerate(rest[:-1]) if a == "--config"), None)
        svc = _plan_service(config, explain=False) if config else None
        build_args: List[str] = []
        build_env = build_image = None
        if svc is not None:
            from fim.core.artifacts import BuildRefused, PlanRequest
            try:
                build_args = _build_arguments(svc, PlanRequest(Path(config)))
                build_env = _build_environment(svc, PlanRequest(Path(config)))
                build_image = _build_image(svc, PlanRequest(Path(config)))
            except BuildRefused as e:
                print(f"{args.benchmark}: {e}")
                return 1
        root = Path(getattr(spec, "root", "") or Path.cwd())
        rc = _build_local(argparse.Namespace(
            benchmark=str(root / "benchmarks" / args.benchmark), rest=build_args,
            env=build_env, image=build_image))
        if rc != 0:
            return rc
        if svc is not None:
            _publish_build_record(svc, PlanRequest(Path(config)))
            svc.hasher.save()
    from fim.scripts.run_golden import main as run_golden_main
    sys.argv = ["run_golden", args.benchmark, *args.rest]
    return run_golden_main() or 0


# Commands that read state and print it. A campaign or a golden run is
# expected to narrate itself; these are not.
_QUIET_COMMANDS = frozenset({"doctor", "update", "sim", "sdk", "report", "results",
                             "remote", "runs", "server", "init", "template", "setup", "probe",
                             "uninstall"})

def _cmd_remote(args: argparse.Namespace) -> int:
    from fim.remote.commands import cmd_remote
    return cmd_remote(list(args.rest))


def _cmd_runs(args: argparse.Namespace) -> int:
    from fim.remote.commands import cmd_runs
    return cmd_runs(list(args.rest))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="hfim",
        description="HFIM: fault injection against packaged simulators.")
    parser.add_argument("--version", action="version", version=f"hfim {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="check what this machine can run")
    p.add_argument("--board", metavar="BOARD_YAML",
                   help="check only what the machine this board is plugged into needs "
                        "(its board.yaml's hardware.host)")
    p.add_argument("--on", metavar="NAME",
                   help="check the route to a Server instead: route, credential, API, preflight")
    p.add_argument("--json", action="store_true",
                   help="on a Server: print the server section as JSON (exit 0 when it passes)")
    p.set_defaults(func=_cmd_doctor)

    p = sub.add_parser("update", help="reinstall this tool at a given version")
    p.add_argument("version", nargs="?",
                   help="a release such as v1.15.6, or a git branch such as main "
                        "(default: the latest release)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the command without running it")
    p.set_defaults(func=_cmd_update)

    p = sub.add_parser(
        "run", help="run one campaign inline",
        epilog="Also accepted, and passed through:\n"
               "  --workers N        run N injections in parallel\n"
               "  --inject-index I   run only the faultlist entry at 0-based position I,\n"
               "                     in injection_id order (QEMU, RTL and OVP): the row with\n"
               "                     injection_id I+1 of a drawn faultlist; a\n"
               "                     faultlist_csv replay keeps the IDs of its file\n"
               "  --campaign-id CID  name the results directory\n"
               "  --log-level LEVEL  DEBUG, INFO, WARNING or ERROR\n"
               "  -v                 same as --log-level DEBUG\n"
               "  --log-file PATH    where the log goes (default: logs/fim.log)",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("campaign", help="campaign yaml")
    p.add_argument("rest", nargs=argparse.REMAINDER,
                   help=argparse.SUPPRESS)
    p.add_argument("--no-build", action="store_true",
                   help="do not build the benchmark even when no ELF exists")
    p.add_argument("--no-golden", action="store_true",
                   help="do not measure the golden reference: refuse when it is missing or stale")
    p.add_argument("--no-install", action="store_true",
                   help="do not install a simulator, SDK or probe the template pins and this "
                        "machine lacks")
    p.add_argument("--explain", action="store_true",
                   help="print what would be built, measured or reused, and why; run nothing")
    p.add_argument("--allow-stale", action="store_true",
                   help="run against the closest golden when the matching one is missing, "
                        "and record the difference in the provenance")
    p.add_argument("--on", metavar="NAME",
                   help="run on this Server (hfim remote list) instead of here")
    p.add_argument("--local", action="store_true",
                   help="run here, whatever HFIM_ON or `hfim remote use` say")
    p.add_argument("--detach", action="store_true",
                   help="on a Server: submit, print the follow-up commands, and return")
    p.add_argument("--no-fetch", action="store_true",
                   help="on a Server: do not copy the results here at the end")
    p.set_defaults(func=_cmd_run)

    p = sub.add_parser("remote", help="the Servers you run campaigns on (add, list, remove, "
                                      "use, login, notify)")
    p.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    p.set_defaults(func=_cmd_remote)

    p = sub.add_parser("runs", help="Submissions on Servers (list, show, attach, cancel, "
                                    "fetch, clean)")
    p.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    p.set_defaults(func=_cmd_runs)

    p = sub.add_parser("golden", help="run the golden reference for a benchmark; "
                                      "`golden list` and `golden prune` manage the Goldens on disk")
    p.add_argument("benchmark")
    p.add_argument("--on", metavar="NAME",
                   help="measure it on this Server (hfim remote list); the Golden stays there")
    p.add_argument("--local", action="store_true",
                   help="measure it here, whatever HFIM_ON or `hfim remote use` say")
    # A golden run needs the ELF as much as a campaign does, so it takes
    # the same flag for the same thing rather than failing where `run`
    # would have built it.
    p.add_argument("--no-build", action="store_true",
                   help="do not build the benchmark even when no ELF exists")
    p.add_argument("rest", nargs=argparse.REMAINDER, help="passed to run_golden")
    p.set_defaults(func=_cmd_golden)

    p = sub.add_parser("init", help="start a campaign repository from a template and "
                                    "install what it needs")
    p.add_argument("template", nargs="?",
                   help="a template's short name (such as nezha-c906-qemu), its repository "
                        "name, or a git URL; on a terminal, none offers a list to pick from")
    p.add_argument("directory", nargs="?",
                   help="where to create it (default: the template's short name)")
    p.add_argument("--yes", action="store_true",
                   help="ask nothing: take the default folder")
    p.add_argument("--no-install", action="store_true",
                   help="only copy the template; install nothing")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("report", help="render a campaign's HTML report")
    p.add_argument("campaign", nargs="?", help="campaign id (default: the most recent)")
    # Flag, then environment, then the conventional directory: the
    # precedence a reader expects, and the same key both commands use.
    p.add_argument("--results-dir", default=None,
                   help="where campaigns live (default: $HFIM_RESULTS_DIR or results)")
    p.add_argument("--output", help="where to write the report")
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("sampling", help="statistical fault injection: size a campaign, "
                                         "or combine per-zone campaigns")
    ssub = p.add_subparsers(dest="sampling_command", required=True)
    q = ssub.add_parser("plan", help="the Leveugle number of injections for a margin")
    q.add_argument("--margin", type=float, required=True, help="half-width, e.g. 0.01")
    q.add_argument("--confidence", type=float, default=0.95)
    q.add_argument("--p", type=float, default=0.5,
                   help="expected rate; 0.5 (the default) is the most conservative")
    q.add_argument("--population", type=int, default=None,
                   help="fault population N (sites in bits x instants); omit for a large N")
    q.add_argument("--with-replacement", action="store_true",
                   help="faults drawn with replacement (the default campaign draw): N "
                        "does not shrink n")
    q.set_defaults(func=_cmd_sampling_plan)
    q = ssub.add_parser("combine", help="one total weighted by zone size from campaigns "
                                        "of one zone each")
    q.add_argument("runs", nargs="+", help="campaign result directories")
    q.add_argument("--outcome", default="sdc")
    q.add_argument("--confidence", type=float, default=0.95)
    q.add_argument("--interval", default="wilson", choices=("wilson", "clopper_pearson"))
    q.add_argument("--group", action="append", default=[], metavar="ZONE=NAME",
                   help="report ZONE under NAME (e.g. .bss=data); groups, never sizes")
    q.add_argument("--allocate", choices=("proportional", "neyman"),
                   help="print the injections per zone a follow-up needs for --margin; "
                        "neyman uses these campaigns as the pilot")
    q.add_argument("--margin", type=float)
    q.add_argument("--json", action="store_true", help="print the result as JSON")
    q.set_defaults(func=_cmd_sampling_combine)

    p = sub.add_parser("config", help="the configuration keys hfim accepts")
    csub = p.add_subparsers(dest="config_command", required=True)
    q = csub.add_parser("keys", help="every campaign key, its Record group and default")
    q.add_argument("--markdown", action="store_true",
                   help="the configuration reference (docs/reference/configuration-keys.md)")
    q.set_defaults(func=_cmd_config_keys)

    p = sub.add_parser("results", help="the bulk artifacts of a campaign")
    p.add_argument("--store", help="store URI (default: the campaign's results_store, or HFIM_RESULTS_STORE)")
    p.add_argument("--campaign", help="campaign yaml to read results_store from")
    rsub = p.add_subparsers(dest="results_command", required=True)
    cid_help = ("one name of at most 128 characters: letters, digits, '.', '_' "
                "and '-', starting with a letter or digit")
    q = rsub.add_parser("list", help="list the campaigns on this machine")
    q.add_argument("--results-dir", default=None,
                   help="where campaigns live (default: $HFIM_RESULTS_DIR or results)")
    q.set_defaults(func=_cmd_results_list)

    q = rsub.add_parser("push", help="archive a campaign directory into the store")
    q.add_argument("campaign_id", help=cid_help)
    q.add_argument("path", help="the campaign directory")
    q.set_defaults(func=_cmd_results)
    q = rsub.add_parser("fetch", help="restore a campaign from the store")
    q.add_argument("campaign_id", help=cid_help)
    q.add_argument("dest", nargs="?", default=".", help="where to restore it")
    q.set_defaults(func=_cmd_results)
    q = rsub.add_parser("url", help="print where a campaign is stored")
    q.add_argument("campaign_id", help=cid_help)
    q.set_defaults(func=_cmd_results)

    p = sub.add_parser("prepare", help="build, measure the Golden and take the Checkpoint a "
                                       "campaign needs, then print their Record Keys")
    p.add_argument("campaign", help="campaign yaml")
    p.add_argument("--json", action="store_true",
                   help="print one JSON object on stdout (keys, injections, harts, plan)")
    p.add_argument("--no-build", action="store_true", help="never build; refuse instead")
    p.add_argument("--no-golden", action="store_true", help="never measure a Golden")
    p.add_argument("--allow-stale", action="store_true",
                   help="accept the closest Build or Golden when the matching one is missing")
    p.add_argument("--build-only", action="store_true",
                   help="build when due, but measure no Golden and take no Checkpoint")
    p.set_defaults(func=_cmd_prepare)

    p = sub.add_parser("build", help="compile a benchmark (the template's build: in hfim.yaml, else the SDK)")
    p.add_argument("benchmark", help="path to the benchmark directory")
    p.add_argument("--on", metavar="NAME",
                   help="build it on this Server (hfim remote list); the Build stays there")
    p.add_argument("--local", action="store_true",
                   help="build it here, whatever HFIM_ON or `hfim remote use` say")
    p.add_argument("rest", nargs=argparse.REMAINDER, help="passed to the build command")
    p.set_defaults(func=_cmd_build)

    p = sub.add_parser("sdk", help="the kit that turns benchmark C into an ELF")
    dsub = p.add_subparsers(dest="sdk_command", required=True)
    for verb, text in (("install", "install an hfim-sdk release into $HFIM_HOME/sdk (the "
                                   "template's pin, else the latest)"),
                       ("update", "install the highest hfim-sdk release inside the pin")):
        q = dsub.add_parser(verb, help=text)
        q.add_argument("spec", nargs="?", metavar="VERSION",
                       help="a version (1.3.0) or a range ('hfim-sdk>=1.3,<2'); default: "
                            "hfim.yaml's sdk: pin, else the latest release")
        q.add_argument("--path", dest="checkout", metavar="CHECKOUT",
                       help="register this checkout as a link instead (a linked checkout, "
                            "for developing the SDK)")
        q.add_argument("--no-update", action="store_true",
                       help="with --path: take the checkout as it is, without pulling first")
        q.add_argument("--dry-run", action="store_true",
                       help="say what would be installed without installing it")
        q.set_defaults(func=_cmd_sdk_install)

    p = sub.add_parser("template", help="the template this repository was made from")
    tsub = p.add_subparsers(dest="template_command", required=True)
    q = tsub.add_parser("update", help="bring in the template's changes since hfim init")
    q.add_argument("--dry-run", action="store_true",
                   help="say what would change without changing anything")
    q.add_argument("--base", help="the template commit this repository was copied from, "
                   "when hfim init did not record it")
    q.add_argument("--allow-dirty", action="store_true",
                   help="update even with uncommitted changes; every file it changes is "
                        "copied to .hfim/backup/<time>/ first")
    q.add_argument("--force", action="store_true",
                   help="update a repository that is not under git (no review, no undo)")
    q.set_defaults(func=_cmd_template_update)


    p = sub.add_parser("sim", help="simulator packages")
    ssub = p.add_subparsers(dest="sim_command", required=True)
    q = ssub.add_parser("list", help="list the simulator packages this machine can see")
    q.set_defaults(func=_cmd_sim_list)
    for verb, text in (("install", "build and register a simulator package from its "
                                   "release tag"),
                       ("update", "install a package's pinned or latest release, or rebuild it")):
        q = ssub.add_parser(verb, help=text)
        q.add_argument("package", nargs="?", metavar="NAME[@VERSION]",
                       help="a short name such as qemu, qemu-xuantie, gem5 or ovp (the "
                            "full name, hfim-sim-ovp, works too); a version picks a "
                            "release, none the newest (default: hfim.yaml's simulator: "
                            "pin; outside a campaign repository, `hfim sim install` with "
                            "no name lists the known packages)")
        q.add_argument("path", nargs="?", help=argparse.SUPPRESS)
        q.add_argument("--path", dest="checkout", metavar="CHECKOUT",
                       help="build this checkout where it is instead of a release")
        q.add_argument("--no-build", action="store_true",
                       help="register an already-built package without rebuilding it")
        q.add_argument("--no-update", action="store_true",
                       help="with --path: build the checkout as it is, without pulling first")
        q.add_argument("--rebuild", action="store_true",
                       help="build and register it again even if it is installed")
        q.add_argument("--from-source", action="store_true",
                       help="build the Docker image here even when the release names a "
                            "prebuilt image to download")
        q.add_argument("--dry-run", action="store_true",
                       help="say what would be installed without building anything")
        q.set_defaults(func=_cmd_sim_install)

    p = sub.add_parser("probe", help="probe packages: the GDB server in front of a board")
    psub = p.add_subparsers(dest="probe_command", required=True)
    q = psub.add_parser("list", help="list the probe packages installed here")
    q.set_defaults(func=_cmd_probe_list)
    q = psub.add_parser("install", help="install a probe package from its release tag")
    q.add_argument("package", nargs="?", metavar="NAME[@VERSION]",
                   help="a short name such as openocd or openocd-esp32 (the full name, "
                        "hfim-probe-openocd, works too); a version picks a release, none "
                        "the newest (default: hfim.yaml's probe: pin; outside a campaign "
                        "repository, the list of known packages)")
    q.add_argument("--path", dest="checkout", metavar="CHECKOUT",
                   help="install this checkout instead of a release")
    q.add_argument("--reinstall", action="store_true",
                   help="install it again even if it is installed")
    q.set_defaults(func=_cmd_probe_install)

    p = sub.add_parser("setup", help="check what this campaign repository's template pins "
                                     "(simulator, SDK, probe) and install what is missing")
    p.add_argument("--dry-run", action="store_true",
                   help="print what each pin is and what would be installed; install nothing")
    p.add_argument("--from-source", action="store_true",
                   help="build the simulator's Docker image here even when its release "
                        "names a prebuilt image to download")
    p.set_defaults(func=_cmd_setup)

    p = sub.add_parser("uninstall", help="remove what hfim installed on this machine "
                                         "(a dry run until --yes)")
    p.add_argument("--yes", action="store_true",
                   help="remove it: $HFIM_HOME, native builds, hfim-* images, unused clones")
    p.set_defaults(func=_cmd_uninstall)

    # `hfim server install|update`, run on a Server: exactly these verbs
    # and flags. The handler lives in fim/provision, imported only when
    # the verb runs, so no client command loads it.
    p = sub.add_parser("server", help="install and operate the Server Infrastructure "
                                      "on this Server")
    vsub = p.add_subparsers(dest="server_command", required=True)
    for verb, text in (("install", "install, or apply /etc/hfim/server.yaml to the "
                                   "Active Release"),
                       ("update", "stage the current server release, "
                                  "drain, switch, check, roll back on failure")):
        q = vsub.add_parser(verb, help=text)
        q.add_argument("path", nargs="?", help="use a custom server checkout instead of the release feed")
        if verb == "install":
            forms = q.add_mutually_exclusive_group()
            forms.add_argument("--native", dest="form", action="store_const",
                               const="native", help="systemd units (first install only)")
            forms.add_argument("--docker", dest="form", action="store_const",
                               const="docker", help="containers from a Server Image "
                                                    "(first install only)")
        q.add_argument("--no-update", action="store_true",
                       help="use the checkout as it is, without pulling its remote first")
        q.add_argument("--force", action="store_true",
                       help="cancel running Submissions, or leave unfetched ones "
                            "behind, and print each id")
        q.add_argument("--dry-run", action="store_true",
                       help="print the steps and the files that would change; "
                            "change nothing")
        q.set_defaults(func=_cmd_server)

    # `hfim remote` and `hfim runs` own their whole argument list (their
    # first word may be an option such as --all, which REMAINDER would
    # refuse), so they skip this parser.
    words = list(sys.argv[1:] if argv is None else argv)
    if words and words[0] in ("remote", "runs"):
        args = argparse.Namespace(command=words[0], rest=words[1:],
                                  func=_cmd_remote if words[0] == "remote" else _cmd_runs)
    else:
        args = parser.parse_args(argv)

    # A command that only reports on state should not narrate its own
    # logging setup, and should not leave a logs/ directory wherever it
    # was run. The first import of anything under fim/ brings the file
    # logger up, so this happens before any: set later, it comes too
    # late, and every install leaves ./logs behind.
    if args.command in _QUIET_COMMANDS or (
            args.command == "golden" and args.benchmark in _GOLDEN_VERBS):
        import logging
        import tempfile
        logging.disable(logging.INFO)
        os.environ.setdefault("FIM_LOG_DIR", tempfile.mkdtemp(prefix=f"hfim-{args.command}-"))

    _one_line_warnings()
    return args.func(args)


_PYTHON_FORMATWARNING = warnings.formatwarning
_WARNED: set = set()


def _format_warning(message, category, filename, lineno, line=None) -> str:
    """A UserWarning, which is how hfim warns (a campaign that leaves its
    template's simulator, a Retired Key), as one plain line, once per
    command. Python's own form names the file and line of
    hfim's source that raised it, then prints that line of source; and a
    command that resolves its campaign twice (`hfim run --explain` plans,
    then prints the configuration) would print it twice, since Python shows a
    warning again once any code has touched the warning filters. A line
    already shown formats as nothing, which writes nothing."""
    if issubclass(category, UserWarning):
        if str(message) in _WARNED:
            return ""
        _WARNED.add(str(message))
        return f"warning: {message}\n"
    return _PYTHON_FORMATWARNING(message, category, filename, lineno, line)


def _one_line_warnings() -> None:
    warnings.formatwarning = _format_warning


if __name__ == "__main__":
    raise SystemExit(main())
