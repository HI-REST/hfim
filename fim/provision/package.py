# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server Package Manifest: `manifest.yaml` at the root of hfim-server.

The same file kind as a simulator package manifest and hfim-sdk's. It is
the published language between the two contexts: hfim reads the
Components and the file of each Server Form from it, and names none of
them in code. A new Component, such as the Public Endpoint, is a
manifest entry and needs no change to hfim.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from fim.core.simulator_manifest import core_in_range
from fim.provision import Refused

SERVER_PACKAGE = "hfim-server"

_KEYS = {"name", "version", "core", "python", "components", "forms"}


@dataclass(frozen=True)
class Component:
    name: str
    per: str                      # "account" or "server"
    health: Optional[str] = None


@dataclass
class ServerPackageManifest:
    path: Path
    name: str
    version: str
    core: str
    python: str
    components: Dict[str, Component]
    forms: Dict[str, Dict] = field(default_factory=dict)

    @property
    def checkout(self) -> Path:
        return self.path.parent

    def has_component(self, name: str) -> bool:
        return name in self.components

    def form(self, form: str) -> Dict:
        spec = self.forms.get(form)
        if not spec:
            raise Refused(f"{self.name}@{self.version} has no {form!r} Server Form",
                          fix=f"use one of: {', '.join(sorted(self.forms))}")
        return spec

    def file(self, form: str, key: str) -> Path:
        """The checkout path of one file that a Server Form names."""
        value = self.form(form).get(key)
        if not value:
            raise Refused(f"{self.path} names no {key!r} for the {form} form")
        return self.checkout / str(value)

    def units(self, form: str = "native") -> List[Path]:
        return [self.checkout / str(u) for u in (self.form(form).get("units") or [])]

    def unit_for(self, component: str) -> Optional[str]:
        """The unit template file name of a per-account Component.

        Matched by the Component name inside the template file name, so a
        renamed unit only needs its manifest entry.
        """
        for unit in self.units("native"):
            if component in unit.name:
                return unit.name
        return None

    def accepts_core(self, core_version: str) -> bool:
        return core_in_range(self.core, core_version)


def load_package(checkout: Path) -> ServerPackageManifest:
    path = Path(checkout) / "manifest.yaml"
    if not path.is_file():
        raise Refused(f"{checkout} is not an hfim-server checkout (no manifest.yaml)",
                      fix="give the path of an hfim-server checkout")
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise Refused(f"{path} is not readable YAML: {exc}") from None
    unknown = sorted(set(data) - _KEYS)
    if unknown:
        raise Refused(f"{path}: unknown key {unknown[0]!r}")
    for key in ("name", "version", "core", "components", "forms"):
        if not data.get(key):
            raise Refused(f"{path}: manifest lacks {key!r}")
    components = {}
    for name, spec in (data.get("components") or {}).items():
        spec = spec or {}
        per = spec.get("per")
        if per not in ("account", "server"):
            raise Refused(f"{path}: component {name!r} needs per: account or server")
        components[name] = Component(name, per, spec.get("health"))
    return ServerPackageManifest(
        path=path, name=str(data["name"]), version=str(data["version"]),
        core=str(data["core"]), python=str(data.get("python") or ">=3.11"),
        components=components, forms=dict(data.get("forms") or {}))
