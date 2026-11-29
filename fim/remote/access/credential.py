# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Port: Credential. The proof of the Member's identity a request carries.

    headers(entry, route, refresh=False) -> {header: value}

`none` and `peer` add no header; `token`, `keychain` and `command` add
`Authorization: Bearer <token>`. On a 401 the ApiClient asks once more with
refresh=True and repeats the request once.
"""
from typing import Dict, List, Optional

from .spec import AdapterSpec


class CredentialError(Exception):
    """No usable Credential. The message names the fix."""


class CredentialAdapter:
    KIND = ""
    SETTINGS: frozenset = frozenset()
    # Whether `hfim remote login NAME` can store a token for this kind.
    STORES_TOKEN = False

    def __init__(self, spec: AdapterSpec, server: str):
        self.spec, self.server = spec, server

    @classmethod
    def validate(cls, spec: AdapterSpec, server: str) -> List[str]:
        return []

    @classmethod
    def needs_identity_route(cls) -> bool:
        return False

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        raise NotImplementedError

    def store(self, token: str) -> None:
        raise CredentialError(f"the {self.KIND} Credential does not store a token")


def bearer(token: Optional[str]) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
