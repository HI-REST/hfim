# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""SimulatorInstall: the simulator as it is installed on this machine.

A campaign that names a package (`simulator: hfim-sim-qemu@9.2.3`) is
identified by the installed manifest plus, in the docker form, the local
image id, or in the native form the content of the QEMU binaries and
plugins the manifest names. A campaign with no package is identified by the content of the binary
the Simulator Machine Binding picks (fim.core.machine_binding: qemu_path or
gem5_binary, the toolchain profile, FIM_GEM5_BINARY, the machine default),
the one the golden and the campaign launch. A hardware campaign runs on no
simulator: it is identified by its probe package. The
value says the form (`image:` or `native:`), so the two forms of one
package never share a Golden. Install locations never enter a
value.
"""
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from ..hashing import ContentHasher
from ..inputs import InputFingerprint, LoadedCampaign, SimulatorRefused
from ..records import ABSENT, canonical_json, sha256_bytes


def docker_image_id(image: str) -> Optional[str]:
    """The local id of an image, or None when docker or the image is
    missing. The id changes whenever the image is rebuilt, also under the
    same tag."""
    try:
        done = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    out = done.stdout.strip()
    return out if done.returncode == 0 and out else None


class PackageSimulator:
    def __init__(self, hasher: ContentHasher, core_version: str, image_id=None):
        self.hasher, self.core_version = hasher, core_version
        self._image_id = image_id
        self._cache: Dict[str, InputFingerprint] = {}

    def fingerprint(self, lc: LoadedCampaign) -> InputFingerprint:
        key = str(lc.path)
        if key not in self._cache:
            self._cache[key] = self._fingerprint(lc)
        return self._cache[key]

    def _fingerprint(self, lc: LoadedCampaign) -> InputFingerprint:
        cfg = lc.config
        if lc.campaign.backend == "hardware":
            return self._hardware(cfg)
        if lc.campaign.simulator:
            return self._package(lc, cfg)
        if lc.campaign.backend in ("ovp", "rtl"):
            raise SimulatorRefused(
                f"an {lc.campaign.backend.upper()} campaign names its simulator package "
                f"(simulator: hfim-sim-{lc.campaign.backend}@<version>); without one it has "
                f"no identity to measure")
        # The binary the campaign and the golden launch: the Simulator
        # Machine Binding, from the Build's ELF.
        from fim.core.machine_binding import gem5_binding, qemu_binding
        if lc.campaign.backend.startswith("gem5"):
            return InputFingerprint("simulator", "gem5", self._binary(gem5_binding(cfg).binary))
        from .config import RepoBuildOutputs
        elf = RepoBuildOutputs().files(lc).get("program_elf")
        binary = qemu_binding(cfg, str(elf) if elf else None).binary
        return InputFingerprint("simulator", "qemu_path", self._binary(binary))

    def _hardware(self, cfg: Mapping[str, Any]) -> InputFingerprint:
        """A physical board: the probe package the campaign names, by the
        content of its manifest and of the GDB server it starts. A campaign
        may name none (hardware.probe.managed: false, a server already
        running), or one that is not installed here (`unresolved`; a managed
        probe is refused when the run starts it)."""
        from fim.core.hardware_view import hardware_view
        from fim.core.simulator_manifest import SimulatorManifestError, resolve_probe
        parts: Dict[str, Any] = {"probe": None}
        try:
            resolved = resolve_probe(cfg, self.core_version)
        except SimulatorManifestError:
            resolved, parts["probe"] = None, "unresolved"
        if resolved is not None:
            manifest, root = resolved
            data = json.dumps(manifest, sort_keys=True, default=str).encode()
            parts["probe"] = {"manifest": sha256_bytes(data),
                              "server": self._probe_server(manifest, root)}
        # The pc trigger's golden counts the hits of its injection point
        # (window_hits), so the point is in the key and a golden of another
        # point, or of the time trigger, is never reused for it.
        view = hardware_view(cfg)
        if view.trigger == "pc":
            parts["pc_hits"] = [view.inject_at_symbol, point_number(view.inject_at_addr),
                                point_number(view.inject_at_offset)]
        return InputFingerprint("simulator", "hardware",
                                "hardware:" + sha256_bytes(canonical_json(parts)))

    def _probe_server(self, manifest: Mapping[str, Any], root: str) -> str:
        """The content of the server program, found as ProbeServer finds it."""
        import os
        command = str((manifest.get("server") or {}).get("command") or "")
        command = os.path.expanduser(os.path.expandvars(command.replace("{root}", root)))
        packaged = os.path.join(root, command)
        return self._binary(packaged if os.path.isfile(packaged) else command)

    def _binary(self, binary: Optional[str]) -> str:
        if not binary:
            return "unresolved"
        import shutil
        found = shutil.which(str(binary)) or (str(binary) if Path(str(binary)).is_file() else None)
        if not found:
            return "unresolved"
        return "native:" + self.hasher.hash_file(Path(found))

    def _package(self, lc: LoadedCampaign, cfg: Mapping[str, Any]) -> InputFingerprint:
        from fim.core.simulator_manifest import SimulatorManifestError, resolve_simulator
        from fim.utils import board
        try:
            sim = resolve_simulator(cfg, self.core_version)
        except SimulatorManifestError as e:
            raise SimulatorRefused(str(e)) from None
        name = f"{sim.name}@{sim.version}"
        try:
            board.check_qemu_patches(cfg, sim.raw)
        except ValueError as e:
            raise SimulatorRefused(str(e)) from None
        parts: Dict[str, Any] = {
            "manifest": self.hasher.hash_file(Path(sim.manifest_path)),
            "form": sim.form,
        }
        if sim.form == "docker":
            lookup = self._image_id or docker_image_id
            image_id = lookup(sim.image) if sim.image else None
            if not image_id:
                raise SimulatorRefused(
                    f"{name}: the docker image {sim.image} is not on this machine "
                    f"(hfim sim install {sim.name})")
            parts["image"] = image_id
            prefix = "image:"
        else:
            parts["binaries"] = {k: self.hasher.hash_file(Path(v))
                                 for k, v in sorted(sim.binaries.items())}
            parts["plugins"] = {k: self.hasher.hash_file(Path(v))
                                for k, v in sorted(sim.plugins.items())}
            prefix = "native:"
        # Files of the execution host's own runtime the package runs on
        # (manifest host.files, e.g. a vendor runtime library and processor
        # model): a different SDK or model is a different Golden.
        host_files = ((sim.raw or {}).get("host") or {}).get("files") or {}
        if host_files:
            import os
            hashed = {}
            for k, v in sorted(host_files.items()):
                path = os.path.expandvars(str(v))
                if "${" in path or not Path(path).is_file():
                    raise SimulatorRefused(
                        f"{name}: the runtime file {k} ({path}) is not on this machine; "
                        f"set the variables the package's host.requires names")
                hashed[str(k)] = self.hasher.hash_file(Path(path))
            parts["host_files"] = hashed
        if lc.campaign.backend == "ovp":
            from fim.core.artifacts.records import OVP_MEASUREMENT_VERSION
            parts["ovp_measurement"] = OVP_MEASUREMENT_VERSION
            # Several harts: a breakpoint draw's golden is stepped (the
            # histogram over every hart), any other is plain; the mode is
            # in the key so a plain golden is never reused for a draw.
            # One hart: unchanged.
            from fim.core.ovp_view import ovp_view
            v = ovp_view(cfg)
            if isinstance(v.num_cores, int) and v.num_cores > 1:
                drawn_bp = v.injection_mode == "breakpoint" and not v.faultlist_csv
                parts["ovp_golden_mode"] = "stepped" if drawn_bp else "plain"
        if lc.campaign.backend == "rtl":
            from fim.core.artifacts.records import RTL_MEASUREMENT_VERSION
            parts["rtl_measurement"] = RTL_MEASUREMENT_VERSION
            # injection_mode: breakpoint: the golden records the arrivals at
            # its point (--arrival-addr), so the point is in the key and a
            # golden of another point, or of none, is never reused for it.
            # Any other RTL campaign: unchanged.
            from fim.core.rtl_view import rtl_view
            r = rtl_view(cfg)
            if r.injection_mode == "breakpoint":
                parts["rtl_arrivals"] = [r.inject_at_symbol, point_number(r.inject_at_addr),
                                         point_number(r.inject_at_offset)]
        return InputFingerprint("simulator", name, prefix + sha256_bytes(canonical_json(parts)))


def point_number(value):
    """An address or offset of a breakpoint point as the key holds it: a
    number however the campaign spells it (4, "4", "0x4"), None unstated."""
    if value in (None, ""):
        return None
    try:
        return int(str(value), 0)
    except ValueError:
        return str(value)


__all__ = ["PackageSimulator", "docker_image_id", "ABSENT"]
