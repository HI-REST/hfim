# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""keychain: the Access Token in the operating system secret store, stored
by `hfim remote login NAME`. Uses the system keyring."""
from typing import Dict

from ..credential import CredentialAdapter, CredentialError, bearer

_ACCOUNT = "access-token"


def _keyring():
    try:
        import keyring
    except ImportError:
        raise CredentialError("the keychain Credential needs the keyring package: "
                              "pip install keyring") from None
    return keyring


class KeychainCredential(CredentialAdapter):
    """The token in the OS keychain, under service `hfim:<server name>`
    unless `service` says otherwise. `hfim remote login NAME` stores it."""
    KIND = "keychain"
    SETTINGS = frozenset({"service"})
    STORES_TOKEN = True

    def _service(self) -> str:
        return str(self.spec.settings.get("service") or f"hfim:{self.server}")

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        try:
            token = _keyring().get_password(self._service(), _ACCOUNT)
        except CredentialError:
            raise
        except Exception as e:  # a locked or absent keychain backend
            raise CredentialError(f"{self.server}: the keychain did not answer: {e}") from None
        if not token:
            raise CredentialError(f"{self.server}: no Access Token in the keychain; "
                                  f"run hfim remote login {self.server}")
        return bearer(token)

    def store(self, token: str) -> None:
        try:
            _keyring().set_password(self._service(), _ACCOUNT, token)
        except CredentialError:
            raise
        except Exception as e:
            raise CredentialError(f"{self.server}: the keychain refused the token: {e}") from None
