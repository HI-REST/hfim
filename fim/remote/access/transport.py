# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Port: Transport. How Server API requests reach the Gateway of the Member.

    open(entry)  -> Route   makes the route usable, or raises RouteError
    close(route) -> None    always safe to call, also after a failure

A Route is a base URL the ApiClient can reach (https://..., http://127.0.0.1:N
or http+unix:///path), optional TLS settings, and whether the route proves
the login of the Member (the `peer` Credential needs that).
"""
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

from .spec import AdapterSpec


class RouteError(Exception):
    """The route did not open. Carries the Site hint of the Server Entry."""

    def __init__(self, message: str, hint: str = ""):
        self.message, self.hint = message, hint
        super().__init__(message + (f"\n  hint: {hint}" if hint else ""))


@dataclass
class Route:
    base_url: str
    tls: Optional[str] = None          # a CA file, or None for the system store
    proves_identity: bool = False
    proxy: Optional[str] = None
    handle: Any = None                 # opaque to everything outside access/
    _closer: Optional[Callable[["Route"], None]] = field(default=None, repr=False)
    closed: bool = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._closer is not None:
            self._closer(self)


class TransportAdapter:
    """Base of every Transport Adapter. SETTINGS names every key the adapter
    reads; any other key in its block is a validation error."""
    KIND = ""
    SETTINGS: frozenset = frozenset()

    def __init__(self, spec: AdapterSpec):
        self.spec = spec

    @classmethod
    def proves_identity(cls, spec: AdapterSpec) -> bool:
        return False

    @classmethod
    def validate(cls, spec: AdapterSpec, api: Optional[str]) -> List[str]:
        return []

    def open(self, name: str, api: Optional[str], hint: str) -> Route:
        raise NotImplementedError

    def close(self, route: Route) -> None:
        pass
