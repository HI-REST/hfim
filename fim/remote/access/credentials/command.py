# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""command: a local command prints the Access Token (a password manager,
a single sign-on tool). The token is kept in process memory for `ttl`
seconds and never written."""
import subprocess
import time
from typing import Dict, List, Tuple

from ..credential import CredentialAdapter, CredentialError, bearer

# (server, command) -> (token, expiry). Process memory only, never written.
_CACHE: Dict[Tuple[str, str], Tuple[str, float]] = {}


class CommandCredential(CredentialAdapter):
    """A local command prints the token; it is kept for `ttl` seconds."""
    KIND = "command"
    SETTINGS = frozenset({"command", "ttl"})

    @classmethod
    def validate(cls, spec, server: str) -> List[str]:
        errors = []
        if not spec.settings.get("command"):
            errors.append("credential.command: the command that prints the token is missing")
        ttl = spec.settings.get("ttl", 0)
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl < 0:
            errors.append("credential.ttl: must be a number of seconds")
        return errors

    def headers(self, proves_identity: bool, refresh: bool = False) -> Dict[str, str]:
        cmd = str(self.spec.settings["command"])
        key = (self.server, cmd)
        cached = _CACHE.get(key)
        if cached and not refresh and cached[1] > time.monotonic():
            return bearer(cached[0])
        try:
            done = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True,
                                  timeout=60, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            raise CredentialError(f"{self.server}: the token command did not run: {e}") from None
        token = done.stdout.strip().splitlines()[0].strip() if done.stdout.strip() else ""
        if done.returncode != 0 or not token:
            raise CredentialError(f"{self.server}: the token command failed "
                                  f"(exit {done.returncode}) or printed nothing")
        ttl = float(self.spec.settings.get("ttl", 0) or 0)
        if ttl > 0:
            _CACHE[key] = (token, time.monotonic() + ttl)
        return bearer(token)
