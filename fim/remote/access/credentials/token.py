# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""token: an Access Token from a file (mode 0600 required) or a variable."""
import os
import stat
from pathlib import Path
from typing import Dict, List

from ..credential import CredentialAdapter, CredentialError, bearer


def _group_or_world_readable(path: Path) -> bool:
    return bool(path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


class TokenCredential(CredentialAdapter):
    """A token from a file (mode 0600) or from a variable."""
    KIND = "token"
    SETTINGS = frozenset({"file", "env"})

    @classmethod
    def validate(cls, spec, server: str) -> List[str]:
        s = spec.settings
        if bool(s.get("file")) == bool(s.get("env")):
            return ["credential: a token Credential takes exactly one of file or env"]
        if s.get("file"):
            path = Path(str(s["file"])).expanduser()
            if path.is_file() and _group_or_world_readable(path):
                return [f"credential.file: {path} can be read by other accounts; "
                        f"run chmod 600 {path}"]
        return []

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        s = self.spec.settings
        if s.get("env"):
            value = os.environ.get(str(s["env"]), "").strip()
            if not value:
                raise CredentialError(f"{self.server}: the variable {s['env']} holds no token")
            return bearer(value)
        path = Path(str(s.get("file", ""))).expanduser()
        if not path.is_file():
            raise CredentialError(f"{self.server}: the token file {path} does not exist")
        if _group_or_world_readable(path):
            raise CredentialError(f"{self.server}: the token file {path} can be read by other "
                                  f"accounts; run chmod 600 {path}")
        value = path.read_text().strip()
        if not value:
            raise CredentialError(f"{self.server}: the token file {path} is empty")
        return bearer(value)
