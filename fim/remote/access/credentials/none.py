# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""none: no header, for a Public Endpoint that the Site protects by its
network only."""
from typing import Dict

from ..credential import CredentialAdapter


class NoneCredential(CredentialAdapter):
    """No header: a Public Endpoint that the Site protects by its network."""
    KIND = "none"

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        return {}
