# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Access: the Transport and Credential ports and their adapters.

This package is the only code in hfim that reads the kind of a
Transport or a Credential, or imports an adapter module (guarded by
tests/remote/test_invariants.py). Everything else
calls the functions below with a Server Entry and gets back a Route, a set
of headers, a list of validation errors or a line of text.

A Site that needs something new writes a Server Entry with the `command`
Transport or the `command` Credential, or adds one adapter module here and
registers it below. It never changes code outside this package.
"""
from typing import Any, Dict, List, Optional, Type

from .credential import CredentialAdapter, CredentialError
from .credentials.command import CommandCredential
from .credentials.keychain import KeychainCredential
from .credentials.none import NoneCredential
from .credentials.peer import PeerCredential
from .credentials.token import TokenCredential
from .spec import AdapterSpec, spec_from
from .transport import Route, RouteError, TransportAdapter
from .transports.command import CommandTransport
from .transports.direct import DirectTransport
from .transports.ssh_tunnel import SshTunnelTransport

TRANSPORTS: Dict[str, Type[TransportAdapter]] = {
    a.KIND: a for a in (DirectTransport, CommandTransport, SshTunnelTransport)}
CREDENTIALS: Dict[str, Type[CredentialAdapter]] = {
    a.KIND: a for a in (NoneCredential, TokenCredential, KeychainCredential,
                        CommandCredential, PeerCredential)}

DEFAULT_TRANSPORT = "direct"
# The Credential a Server Entry gets when it names none: a route that
# proves the login needs nothing more, an open port needs a token.
_DEFAULT_CREDENTIAL = {True: "peer", False: "keychain"}


def register_transport(adapter: Type[TransportAdapter]) -> None:
    """Add an adapter at run time (tests register their fakes this way)."""
    TRANSPORTS[adapter.KIND] = adapter


def register_credential(adapter: Type[CredentialAdapter]) -> None:
    CREDENTIALS[adapter.KIND] = adapter


def parse_transport(raw: Any) -> AdapterSpec:
    return spec_from(raw, DEFAULT_TRANSPORT)


def parse_credential(raw: Any, transport: AdapterSpec) -> AdapterSpec:
    if raw is None:
        adapter = TRANSPORTS.get(transport.kind)
        proves = bool(adapter and adapter.proves_identity(transport))
        return AdapterSpec(_DEFAULT_CREDENTIAL[proves], {})
    return spec_from(raw, _DEFAULT_CREDENTIAL[False])


def validate(name: str, api: Optional[str], transport: AdapterSpec,
             credential: AdapterSpec) -> List[str]:
    """Every problem of one Server Entry, each naming its key."""
    errors: List[str] = []
    t = TRANSPORTS.get(transport.kind)
    c = CREDENTIALS.get(credential.kind)
    if t is None:
        errors.append(f"transport.kind: unknown kind {transport.kind!r} "
                      f"(known: {', '.join(sorted(TRANSPORTS))})")
    else:
        for key in sorted(set(transport.settings) - t.SETTINGS):
            errors.append(f"transport.{key}: the {t.KIND} Transport does not read this setting")
        errors.extend(t.validate(transport, api))
    if c is None:
        errors.append(f"credential.kind: unknown kind {credential.kind!r} "
                      f"(known: {', '.join(sorted(CREDENTIALS))})")
    else:
        for key in sorted(set(credential.settings) - c.SETTINGS):
            errors.append(f"credential.{key}: the {c.KIND} Credential does not read this setting")
        errors.extend(c.validate(credential, name))
    if t is not None and c is not None and c.needs_identity_route() \
            and not t.proves_identity(transport):
        errors.append(f"credential.kind: {c.KIND} needs a Transport that proves the login; "
                      f"the {t.KIND} Transport does not")
    return errors


def _transport(entry) -> TransportAdapter:
    adapter = TRANSPORTS.get(entry.transport.kind)
    if adapter is None:
        raise RouteError(f"{entry.name}: unknown Transport kind {entry.transport.kind!r}",
                         entry.site_hint)
    return adapter(entry.transport)


def _credential(entry) -> CredentialAdapter:
    adapter = CREDENTIALS.get(entry.credential.kind)
    if adapter is None:
        raise CredentialError(f"{entry.name}: unknown Credential kind {entry.credential.kind!r}")
    return adapter(entry.credential, entry.name)


_OPEN_ROUTES: List[Route] = []
_TERM_HANDLER_SET = False


def _on_sigterm(signum, frame) -> None:
    """Close every open route, then end the process the way SIGTERM does
    by default, so a route's own process (`ssh -N -L`, a Site's tunnel
    command) is not left running when the client is terminated."""
    import os
    import signal
    for route in list(_OPEN_ROUTES):
        try:
            route.close()
        except Exception:  # noqa: BLE001 - every route gets its close
            pass
    _OPEN_ROUTES.clear()
    previous = _PREVIOUS_TERM[0]
    if callable(previous):
        previous(signum, frame)
        return
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


_PREVIOUS_TERM: List[Any] = [None]


def _watch_sigterm() -> None:
    """Install the SIGTERM handler once, from the main thread only (Python
    accepts signal handlers there alone)."""
    global _TERM_HANDLER_SET
    import signal
    import threading
    if _TERM_HANDLER_SET or threading.current_thread() is not threading.main_thread():
        return
    previous = signal.getsignal(signal.SIGTERM)
    if previous is signal.SIG_IGN:      # whoever ignores SIGTERM keeps it ignored
        return
    _PREVIOUS_TERM[0] = previous
    signal.signal(signal.SIGTERM, _on_sigterm)
    _TERM_HANDLER_SET = True


def open_route(entry) -> Route:
    """Open the route of a Server Entry. The Route closes itself through
    route.close(), which is safe to call more than once, and on SIGTERM."""
    adapter = _transport(entry)
    route = adapter.open(entry.name, entry.api, entry.site_hint)
    route._closer = adapter.close
    _watch_sigterm()
    _OPEN_ROUTES.append(route)
    return route


def close_route(route: Optional[Route]) -> None:
    if route is not None:
        if route in _OPEN_ROUTES:
            _OPEN_ROUTES.remove(route)
        route.close()


def credential_headers(entry, route: Route, refresh: bool = False) -> Dict[str, str]:
    return _credential(entry).headers(route.proves_identity, refresh=refresh)


def store_token(entry, token: str) -> None:
    """`hfim remote login`: keep the token where this entry's Credential
    reads it. Refused for a Credential that does not store one."""
    cred = _credential(entry)
    if not cred.STORES_TOKEN:
        raise CredentialError(
            f"{entry.name}: its Credential reads the token from its own source; "
            f"`hfim remote login` stores tokens for the keychain Credential only")
    cred.store(token)


def describe(entry) -> str:
    """One line for listings and logs: the route and the credential."""
    return f"{entry.transport.kind} + {entry.credential.kind}"


def transport_name(entry) -> str:
    """The Transport kind as data, for the Provenance Neutral entry."""
    return entry.transport.kind


def render_command(entry) -> Optional[str]:
    """The route command an entry runs, with placeholders left in, for
    `hfim doctor --on` and `hfim remote list`. None when there is none."""
    adapter = _transport(entry)
    return adapter.command() if isinstance(adapter, CommandTransport) else None


__all__ = [
    "AdapterSpec", "CredentialError", "Route", "RouteError", "close_route",
    "credential_headers", "describe", "open_route", "parse_credential",
    "parse_transport", "register_credential", "register_transport", "render_command",
    "store_token", "transport_name", "validate",
]
