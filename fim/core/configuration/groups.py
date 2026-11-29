# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The resolved configuration by Record group.

The Records hash the resolved configuration by the group each Setting
declares in the Key Schema. This is the one walk over every
resolved value outside the Resolver; the Staleness service takes each
value with its group from here.
"""

from __future__ import annotations

from typing import Any, Iterator, Mapping, Tuple

from fim.core.configuration.schema import Group


def grouped(config: Mapping[str, Any]) -> Iterator[Tuple[str, Any, Group]]:
    """(key, value, group) for every value of a resolved configuration. An
    `x_` note is Neutral; a key the schema does not know counts as Execution
    Setup (classification.classify), so it can only cause a new Golden."""
    from fim.core.artifacts.classification import classify
    for key, value in config.items():
        yield key, value, classify(key)


def settings_only(config: Mapping[str, Any]) -> dict:
    """The resolved values without the bookkeeping the loader keeps under a
    leading underscore (the files it included, the template's pin)."""
    return {k: v for k, v in config.items() if not str(k).startswith("_")}


def build_record_settings(config: Any) -> Tuple[dict, list]:
    """The resolved values as the Build Record names them, and the files
    the resolution included (absolute paths, the chain in reading order)."""
    from pathlib import Path
    root = Path(getattr(config, "root", "") or ".")
    files = [(root / str(f.get("path"))).resolve()
             for f in config.get("_included_files") or ()]
    return settings_only(config), files
