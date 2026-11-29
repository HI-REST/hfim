# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The settings of one Transport or Credential as a Server Entry declares
them: a kind and a mapping that only the adapter of that kind reads.

The domain carries these values around and never looks inside. Only
fim/remote/access/ reads the kind.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping


@dataclass(frozen=True)
class AdapterSpec:
    kind: str
    settings: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, **dict(self.settings)}


def spec_from(raw: Any, default_kind: str) -> AdapterSpec:
    """A spec from the YAML form: a mapping with `kind` and the settings
    beside it. A missing block takes the default kind with no settings."""
    if raw is None:
        return AdapterSpec(default_kind, {})
    if isinstance(raw, str):
        return AdapterSpec(raw, {})
    if not isinstance(raw, Mapping):
        raise TypeError(f"must be a mapping with a kind, got {type(raw).__name__}")
    data = dict(raw)
    kind = data.pop("kind", None) or default_kind
    return AdapterSpec(str(kind), data)
