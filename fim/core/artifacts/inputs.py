# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ports: how the Staleness service reads Inputs.

The service depends on these interfaces only. Adapters for the SDK, the
template, the simulator packages and board.yaml live in adapters/.
Tests use in-memory adapters.
"""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, List, Mapping, Optional, Protocol, Sequence

from .classification import Group


def _schema_environment_inputs():
    from fim.core.configuration.schema import ENVIRONMENT_INPUTS
    return dict(ENVIRONMENT_INPUTS)
from .records import ABSENT, InputFingerprint, sha256_bytes

# The environment variables that change a Build or a Golden Run. The service
# reads no other variable, and only these are forwarded to a Server.
# Toolchain location variables (ZEPHYR_BASE,
# XPACK_CC_DIR, ...), HFIM_HOME and HFIM_RUNTIME are not Inputs: what they
# point at enters through the Toolchain and the Simulator Install.
ENVIRONMENT_INPUTS: Mapping[str, Group] = _schema_environment_inputs()


@dataclass
class LoadedCampaign:
    """A campaign as the loader resolved it."""
    path: Path
    root: Path                       # repository root, the base of every file name
    benchmark: str
    config: Mapping[str, Any]        # defaults applied, included files merged
    template: Mapping[str, Any] = field(default_factory=dict)  # hfim.yaml
    # Files whose content the loaded config was read from: the campaign
    # file, the files it includes, hfim.yaml, board.yaml. Their content
    # enters the Records through the settings and properties, so they are
    # Input files.
    sources: Sequence[Path] = ()

    @property
    def campaign(self):
        """The campaign View of `config`: the adapters
        read the arch, the backend and the Build outputs from it."""
        from fim.campaigns.campaign_view import campaign_spec
        return campaign_spec(self.config)

    @property
    def results(self):
        """The results View of `config`: where its Goldens live."""
        from fim.core.results_view import results_spec
        return results_spec(self.config)


class ConfigLoader(Protocol):
    def load(self, campaign: Path) -> LoadedCampaign: ...


class ProgramInputs(Protocol):
    def benchmark_source(self, campaign: LoadedCampaign) -> Sequence[Path]: ...
    def shared_source(self, campaign: LoadedCampaign) -> Sequence[Path]: ...
    def build_target(self, campaign: LoadedCampaign) -> str: ...
    # The Build Invocation: build_command names it in the Build Record,
    # build_arguments is what the Build is run with after the benchmark
    # path. Both come from one derivation, so the Record describes the
    # compile that ran.
    def build_command(self, campaign: LoadedCampaign) -> Optional[str]: ...
    def build_arguments(self, campaign: LoadedCampaign) -> Sequence[str]: ...
    # The environment the Build runs in (None: this process's).
    def build_environment(self, campaign: LoadedCampaign) -> Optional[Mapping[str, str]]: ...
    # The image the Build runs in (None: this machine).
    def build_image(self, campaign: LoadedCampaign) -> Optional[str]: ...


class ToolchainIdentity(Protocol):
    def fingerprints(self, campaign: LoadedCampaign) -> Sequence[InputFingerprint]: ...


class BuildOutputs(Protocol):
    def build_dir(self, campaign: LoadedCampaign) -> Path: ...
    # program_elf, firmware, boot_image. None: this board has no such file.
    def files(self, campaign: LoadedCampaign) -> Mapping[str, Optional[Path]]: ...


class SimulatorInstall(Protocol):
    def fingerprint(self, campaign: LoadedCampaign) -> InputFingerprint: ...


class BoardDescription(Protocol):
    # Dotted property paths (cpu.clusters, emulation.exit_device) to values.
    def properties(self, campaign: LoadedCampaign) -> Mapping[str, Any]: ...


class Environment(Protocol):
    def get(self, name: str) -> Optional[str]: ...


class ProcessEnvironment:
    def get(self, name: str) -> Optional[str]:
        return os.environ.get(name)


class BuildRefused(Exception):
    """The Build cannot honour this campaign as written, so the plan
    refuses it rather than compile something the campaign did not ask for."""


class ToolchainRefused(BuildRefused):
    """The plan cannot identify the Toolchain, so it refuses the Build."""


class SimulatorRefused(Exception):
    """The Simulator Install cannot run this campaign (a fix the board
    requires is missing, or the install cannot be found), so the plan
    refuses the Golden instead of measuring it on the wrong simulator."""


_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(text: str, env: Environment) -> str:
    def sub(m):
        value = env.get(m.group(1))
        if not value:
            raise ToolchainRefused(f"toolchain item {text!r} needs {m.group(1)}, which is not set")
        return value
    return _VAR.sub(sub, text)


def builds_natively(block: Mapping[str, Any], env: Environment) -> bool:
    """Whether a template's build runs natively: its toolchain block names a
    variable in native_when and that variable has a value here."""
    native_when = block.get("native_when")
    return bool(native_when and env.get(str(native_when)))


def template_toolchain(block: Mapping[str, Any], env: Environment, root: Path,
                       hash_file: Callable[[Path], str],
                       git_state: Callable[[Path], str],
                       command_output: Callable[[str], bytes]) -> List[InputFingerprint]:
    """The Toolchain fingerprints of a template build.

    One `toolchain/build_mode` fingerprint, `image` or `native`, chosen by
    whether the variable `native_when` names has a value. Image mode: the
    content of the Build Image definition (`image`, relative to the
    repository). Native mode: one fingerprint per declared binary (content),
    git directory (commit, +dirty) and command (hash of its output). The
    expanded paths are never part of a value or a name, so two machines
    with the same toolchain under different paths agree.
    """
    native_when = block.get("native_when")
    native = builds_natively(block, env)
    fps = [InputFingerprint("toolchain", "build_mode", "native" if native else "image")]
    if not native:
        image = block.get("image")
        value = hash_file(root / str(image)) if image else ABSENT
        fps.append(InputFingerprint("toolchain", "image", value))
        return fps
    items = block.get("native")
    if not isinstance(items, Mapping) or not any(items.get(k) for k in ("binaries", "git", "commands")):
        raise ToolchainRefused(
            f"{native_when} is set, so this build runs natively, but hfim.yaml declares no "
            f"toolchain.native block (binaries, git, commands): HFIM does not build with a "
            f"Toolchain it cannot identify")
    for item in items.get("binaries") or []:
        path = Path(_expand(str(item), env))
        fps.append(InputFingerprint("toolchain", f"native_binary/{path.name}", hash_file(path)))
    for item in items.get("git") or []:
        path = Path(_expand(str(item), env))
        fps.append(InputFingerprint("toolchain", f"native_git/{path.name}", git_state(path)))
    for i, item in enumerate(items.get("commands") or []):
        out = command_output(_expand(str(item), env))
        fps.append(InputFingerprint("toolchain", f"native_command/{i}", sha256_bytes(out)))
    return fps
