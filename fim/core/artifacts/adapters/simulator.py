# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""SimulatorInstall: the simulator as it is installed on this machine.

A campaign that names a package (`simulator: hfim-sim-qemu@9.2.3`) is
identified by the installed manifest plus, in the docker form, the local
image id, or in the native form the content of the QEMU binaries and
plugins the manifest names. A campaign with no package is identified by the content of the binary
the Simulator Machine Binding picks (fim.core.machine_binding: qemu_path or
gem5_binary, the toolchain profile, FIM_GEM5_BINARY, the machine default),
the one the golden and the campaign launch. The
value says the form (`image:` or `native:`), so the two forms of one
package never share a Golden. Install locations never enter a
value.
"""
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
            # A hardware run starts no simulator: what measured its Golden
            # is the probe and the board's probe configuration.
            return self._probe(cfg)
        if lc.campaign.simulator:
            return self._package(lc, cfg)
        if lc.campaign.backend == "ovp":
            raise SimulatorRefused(
                "an OVP campaign names its simulator package (simulator: "
                "hfim-sim-ovp@<version>); without one it has no identity to measure")
        # The binary the campaign and the golden launch: the Simulator
        # Machine Binding, from the Build's ELF.
        from fim.core.machine_binding import gem5_binding, qemu_binding
        if lc.campaign.backend.startswith("gem5"):
            return InputFingerprint("simulator", "gem5", self._binary(gem5_binding(cfg).binary))
        from .config import RepoBuildOutputs
        elf = RepoBuildOutputs().files(lc).get("program_elf")
        binary = qemu_binding(cfg, str(elf) if elf else None).binary
        return InputFingerprint("simulator", "qemu_path", self._binary(binary))

    def _probe(self, cfg: Mapping[str, Any]) -> InputFingerprint:
        """The hardware measurement setup: the probe package hfim starts
        (its manifest and the server program that actually runs, found as
        the launch finds it) and the probe configuration file the board
        names, by content. When hardware.probe.managed is false the server
        is started outside hfim: no package enters, even one the template
        pins, and the value says so; the board's probe configuration still
        enters. Station details (host, ports, locks) stay out."""
        import os
        import shutil
        from fim.core.hardware_spec import HardwareSpecError, hardware_spec
        from fim.core.hardware_station import ProbeServer, StationError
        from fim.core.simulator_manifest import SimulatorManifestError, resolve_probe
        try:
            spec = hardware_spec(cfg)
            config_file = spec.resolve(spec.probe_config)
        except HardwareSpecError as e:
            raise SimulatorRefused(str(e)) from None
        parts: Dict[str, Any] = {}
        if not spec.probe_managed:
            name, parts["server"] = "probe", "started outside hfim"
        else:
            try:
                resolved = resolve_probe(cfg, self.core_version)
            except SimulatorManifestError as e:
                raise SimulatorRefused(str(e)) from None
            if resolved is None:
                raise SimulatorRefused(
                    "hardware.probe.managed is true but the campaign names no "
                    "probe: package (probe: <name>@<version> in hfim.yaml)")
            manifest, root = resolved
            name = f"{manifest.get('name')}@{manifest.get('version')}"
            parts["manifest"] = sha256_bytes(canonical_json(manifest))
            try:
                launch = ProbeServer.from_manifest(manifest, root, spec)
            except StationError as e:
                raise SimulatorRefused(str(e)) from None
            # The program the launch runs: a path as given, else a bare
            # command on the PATH the launch passes (the manifest's env).
            if os.sep in launch.command:
                found = launch.command if Path(launch.command).is_file() else None
            else:
                found = shutil.which(launch.command, path=launch.env.get("PATH"))
            parts["server"] = self.hasher.hash_file(Path(found)) if found else "unresolved"
        if config_file:
            parts["board_probe_file"] = (self.hasher.hash_file(Path(config_file))
                                     if Path(config_file).is_file() else "missing")
        prefix = "probe:" if spec.probe_managed else "external:"
        return InputFingerprint("simulator", name, prefix + sha256_bytes(canonical_json(parts)))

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
            if lc.campaign.backend.startswith("gem5"):
                # A native gem5 package runs its own golden script from the
                # host: the script the Golden runs is an input of it.
                from fim.core.gem5_launch import gem5_launch
                try:
                    script = gem5_launch(cfg, sim).golden_config
                except ValueError as e:
                    raise SimulatorRefused(str(e)) from None
                if script and Path(str(script)).is_file():
                    parts["golden_script"] = self.hasher.hash_file(Path(str(script)))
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
        return InputFingerprint("simulator", name, prefix + sha256_bytes(canonical_json(parts)))


__all__ = ["PackageSimulator", "docker_image_id", "ABSENT"]
