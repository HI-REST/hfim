# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ProgramInputs and ToolchainIdentity of a template that builds its own
benchmarks (hfim.yaml `build:`), such as a Zephyr kernel and the firmware
that boots it.

Program: the benchmark directory, plus every path hfim.yaml lists under
`build_inputs` (shared code, OS configuration, patches, the build scripts).
Toolchain: the hfim.yaml `toolchain:` block, read by
inputs.template_toolchain.
"""
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence

from ..hashing import ContentHasher
from ..inputs import (BuildRefused, Environment, InputFingerprint, LoadedCampaign,
                      template_toolchain)
from ..records import ABSENT
from .config import template_build


class TemplateProgram:
    def benchmark_source(self, lc: LoadedCampaign) -> Sequence[Path]:
        d = lc.root / "benchmarks" / lc.benchmark
        return [d] if d.exists() else []

    def shared_source(self, lc: LoadedCampaign) -> Sequence[Path]:
        declared = lc.template.get("build_inputs") or []
        out: List[Path] = []
        for item in declared if isinstance(declared, list) else []:
            p = lc.root / str(item)
            if p.exists():
                out.append(p)
        return out

    def build_target(self, lc: LoadedCampaign) -> str:
        return "template"

    def build_command(self, lc: LoadedCampaign) -> Optional[str]:
        self.build_arguments(lc)
        return template_build(lc)

    def build_environment(self, lc: LoadedCampaign):
        """The template's build command runs in this process's environment."""
        return None

    def build_image(self, lc: LoadedCampaign):
        """The template's build command runs on this machine; its own image,
        if it has one, is its command's business."""
        return None

    def build_arguments(self, lc: LoadedCampaign) -> Sequence[str]:
        """The template's command takes the benchmark path and nothing
        else, so a Build Setting the campaign (or a file it includes)
        states would not reach the compile. The plan refuses it instead of
        building without it. A benchmark's fim.yaml Build Settings never reach
        `config` on a template build (the Resolver leaves them out), so
        only the campaign is asked to change one here."""
        from .sdk import BUILD_SETTINGS
        stated = sorted(k for k in BUILD_SETTINGS
                        if lc.config.get(k) is not None and str(lc.config.get(k)).strip())
        if stated:
            raise BuildRefused(
                f"the campaign sets {', '.join(stated)}, but this template builds with its "
                f"own command ({template_build(lc)}, hfim.yaml build:), which takes no build "
                f"settings. Remove the key from the campaign, or change the template's build.")
        return []


def git_state(path: Path) -> str:
    """The commit of a git tree, with +dirty when it has local changes.
    Never its location, so two machines with one tree agree."""
    try:
        commit = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=30)
        if commit.returncode != 0:
            return ABSENT
        dirty = subprocess.run(["git", "-C", str(path), "status", "--porcelain"],
                               capture_output=True, text=True, timeout=60)
        flag = "+dirty" if dirty.stdout.strip() else ""
        return commit.stdout.strip() + flag
    except (OSError, subprocess.SubprocessError):
        return ABSENT


def command_output(command: str) -> bytes:
    try:
        done = subprocess.run(command, shell=True, capture_output=True, timeout=60)
        return done.stdout + done.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return f"cannot run: {e}".encode()


class TemplateToolchain:
    def __init__(self, environment: Environment, hasher: ContentHasher):
        self.environment, self.hasher = environment, hasher

    def fingerprints(self, lc: LoadedCampaign) -> Sequence[InputFingerprint]:
        block = lc.template.get("toolchain")
        if not isinstance(block, dict):
            # A template that does not declare its Toolchain: its build
            # scripts are build_inputs, and nothing else can be said.
            return [InputFingerprint("toolchain", "build_mode", "undeclared")]
        return template_toolchain(block, self.environment, lc.root, self.hasher.hash_file,
                                  git_state=git_state, command_output=command_output)
