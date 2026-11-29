# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The resolved configuration is read-only.

load_config returns a FrozenConfig: a dict whose mutators raise, with its
nested dicts frozen too. A Consumer that needs its own mutable copy takes
one (`dict(config)`, `config.copy()`, `copy.deepcopy(config)`), which the
reader guard counts until the Consumer receives a View.
A value learned while running belongs in the RunContext, never back in the
configuration.
"""

from __future__ import annotations

import copy as _copy
from typing import Any


class ReadOnlyConfigError(TypeError):
    pass


def _refuse(self, *args, **kwargs):
    raise ReadOnlyConfigError(
        "the resolved configuration is read-only: put a "
        "value learned while running in the RunContext (campaign.run_context), or take "
        "a copy with dict(config) for a consumer's own use")


class FrozenConfig(dict):
    __slots__ = ()
    __setitem__ = __delitem__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse
    __ior__ = _refuse

    def copy(self) -> dict:
        return thaw(self)

    def __copy__(self) -> dict:
        return dict(self)

    def __deepcopy__(self, memo) -> dict:
        return _copy.deepcopy(thaw(self), memo)

    def __reduce__(self):
        return (freeze, (thaw(self),))


def freeze(value: Any) -> Any:
    """A FrozenConfig of `value`, nested dicts frozen; other values as they are."""
    if isinstance(value, dict):
        return FrozenConfig({k: freeze(v) for k, v in value.items()})
    return value


def thaw(value: Any) -> Any:
    """A mutable copy: nested FrozenConfigs become plain dicts."""
    if isinstance(value, dict):
        return {k: thaw(v) for k, v in value.items()}
    return value


def _register_yaml() -> None:
    try:
        import yaml
        from yaml.representer import SafeRepresenter
    except ImportError:  # pragma: no cover
        return
    for dumper in (yaml.SafeDumper, yaml.Dumper):
        dumper.add_multi_representer(FrozenConfig, SafeRepresenter.represent_dict)


_register_yaml()


def with_changes(config: Any, drop=(), **changes: Any) -> "FrozenConfig":
    """A new read-only configuration: `config` with some Settings changed or
    removed. For tests that describe "a campaign resolved with these
    settings"; a run never changes its configuration."""
    data = thaw(config)
    for key in drop:
        data.pop(key, None)
    data.update(changes)
    return freeze(data)
