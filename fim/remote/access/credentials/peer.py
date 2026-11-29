# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""peer: no header. The Gateway reads the login from its socket peer, so
the route must prove that login."""
from typing import Dict

from ..credential import CredentialAdapter, CredentialError


class PeerCredential(CredentialAdapter):
    """No header: the Gateway reads the login from its socket peer. Only
    with a Transport whose route proves that login."""
    KIND = "peer"

    @classmethod
    def needs_identity_route(cls) -> bool:
        return True

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        if not proves_identity:
            raise CredentialError(
                f"{self.server}: the peer Credential needs a Transport that proves the login "
                f"(ssh-tunnel, or command with proves_identity: true)")
        return {}
