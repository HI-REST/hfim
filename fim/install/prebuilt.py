# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Downloading a simulator's prebuilt Docker image instead of building it.

A docker-form package whose manifest names runtime.docker.prebuilt (a
registry reference pinned by digest, see fim.core.simulator_manifest) is
installed by pulling that image, checking that Docker holds it under the
pinned digest, and tagging it with the local name in runtime.docker.image,
the name a local build gives it. Nothing else in hfim can tell the two
apart, except the registry entry, which records the reference it came from.

fetch() is the one entry point. It answers with an Outcome: the image is
here (pulled), it could not be pulled and the caller builds it instead
(fallback, with the reason), or it must not be used at all (refused: the
digest Docker reports is not the pinned one).
"""

from __future__ import annotations

import platform as _platform
import subprocess
from dataclasses import dataclass
from typing import Dict, List, Optional

from fim.core.simulator_manifest import SimulatorManifestError, prebuilt_image

PULLED, FALLBACK, REFUSED = "pulled", "fallback", "refused"

# platform.machine() names, as Docker names the same architecture
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
         "armv7l": "arm/v7", "ppc64le": "ppc64le", "s390x": "s390x", "riscv64": "riscv64"}


@dataclass(frozen=True)
class Outcome:
    status: str                       # PULLED, FALLBACK or REFUSED
    reason: str = ""                  # why it fell back or was refused
    ref: Optional[str] = None         # the reference pulled, when PULLED


def _docker(*args: str, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def _last_line(proc: subprocess.CompletedProcess) -> str:
    lines = [l.strip() for l in (proc.stderr or proc.stdout or "").splitlines() if l.strip()]
    return lines[-1][:200] if lines else f"exit status {proc.returncode}"


def host_platform() -> str:
    """The platform Docker runs images for on this machine, as Docker
    names it (linux/amd64, linux/arm64). Docker Desktop runs Linux images
    on a Mac too, so the daemon is asked; when it cannot answer, the CPU
    this process runs on stands in."""
    try:
        r = _docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}", timeout=30)
        answer = r.stdout.strip()
        if r.returncode == 0 and "/" in answer and "<" not in answer:
            return answer
    except (OSError, subprocess.SubprocessError):
        pass
    machine = _platform.machine().lower()
    return "linux/" + _ARCH.get(machine, machine)


def _repo_digests(ref: str) -> List[str]:
    r = _docker("image", "inspect", "--format",
                "{{range .RepoDigests}}{{println .}}{{end}}", ref)
    if r.returncode != 0:
        return []
    return [l.strip() for l in r.stdout.splitlines() if l.strip()]


def fetch(name: str, version: str, data: Dict) -> Optional[Outcome]:
    """Pull the prebuilt image of `data` (a manifest) and tag it as its
    runtime.docker.image. None when the manifest names no prebuilt image,
    so the caller builds as it always has."""
    try:
        image = prebuilt_image(data)
    except SimulatorManifestError as e:
        return Outcome(FALLBACK, str(e))
    if image is None:
        return None
    local = ((data.get("runtime") or {}).get("docker") or {}).get("image")
    if not local:
        return Outcome(FALLBACK, "the manifest names no runtime.docker.image to tag it as")
    host = host_platform()
    if not image.serves(host):
        return Outcome(FALLBACK, f"the prebuilt image is for {', '.join(image.platforms)} "
                                 f"hosts, and this machine is {host}")
    print(f"downloading prebuilt image {image.ref} ...", end=" ", flush=True)
    # No --platform: the digest names one image (or one multi-platform
    # index, from which Docker takes this host's), and an amd64 image on an
    # arm64 host whose manifest lists that host runs emulated, as the image
    # a build there makes would.
    argv = ["pull", "--quiet", image.ref]
    try:
        r = _docker(*argv)
    except (OSError, subprocess.SubprocessError) as e:
        print("failed")
        return Outcome(FALLBACK, f"docker pull could not run ({e})")
    if r.returncode != 0:
        print("failed")
        return Outcome(FALLBACK, f"docker pull failed: {_last_line(r)}")
    held = _repo_digests(image.ref)
    if not any(d.rsplit("@", 1)[-1] == image.digest for d in held):
        print("failed")
        got = ", ".join(sorted({d.rsplit('@', 1)[-1] for d in held})) or "no digest"
        return Outcome(REFUSED,
                       f"the image Docker pulled for {image.ref} has {got}, not the "
                       f"{image.digest} {name}@{version} pins. It is not used, and nothing "
                       f"is built in its place: a registry or mirror answering with another "
                       f"image is a problem to look at, not to work around.")
    t = _docker("tag", image.ref, str(local))
    if t.returncode != 0:
        print("failed")
        return Outcome(FALLBACK, f"docker tag {local} failed: {_last_line(t)}")
    print("done", flush=True)
    return Outcome(PULLED, ref=image.ref)
