# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""direct: HTTPS to a Public Endpoint, with an optional proxy.

Settings: `proxy` (else HTTPS_PROXY from the environment), `ca_file`.
The route is the `api` URL of the Server Entry itself. It proves no login,
so it pairs with a token, a keychain or a command Credential.
"""
from pathlib import Path
from typing import List, Optional

from ..transport import Route, RouteError, TransportAdapter


class DirectTransport(TransportAdapter):
    KIND = "direct"
    SETTINGS = frozenset({"proxy", "ca_file"})

    @classmethod
    def validate(cls, spec, api: Optional[str]) -> List[str]:
        errors = []
        if not api:
            errors.append("api: a direct Transport needs the Server API URL")
        elif not str(api).startswith(("https://", "http://")):
            errors.append(f"api: {api!r} is not an http(s) URL")
        ca = spec.settings.get("ca_file")
        if ca and not Path(str(ca)).expanduser().is_file():
            errors.append(f"transport.ca_file: {ca} does not exist")
        return errors

    def open(self, name: str, api: Optional[str], hint: str) -> Route:
        if not api:
            raise RouteError(f"{name}: no api URL to connect to", hint)
        ca = self.spec.settings.get("ca_file")
        return Route(base_url=str(api).rstrip("/"),
                     tls=str(Path(str(ca)).expanduser()) if ca else None,
                     proves_identity=False,
                     proxy=self.spec.settings.get("proxy") or None)
