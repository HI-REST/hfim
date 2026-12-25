# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ssh-tunnel: a preset of `command`. An ssh login of the Server Account
forwards the Gateway socket to a local socket:

    ssh -N -o ExitOnForwardFailure=yes -o BatchMode=yes [options]
        -L {local_socket}:{socket} -- {ssh}

with `ready: socket`. The ssh login proves the Member, so `peer` pairs with
it. Host keys are checked as ssh checks them: an option that turns host key
checking off is refused, and BatchMode keeps ssh from ever
asking for a password. The destination follows `--`, and one that starts
with '-' is refused, so it is never read as an option (which would bypass
that check).

Settings: `ssh` (destination or alias), `socket` (the Gateway socket on the
Server), `options` (extra ssh arguments, a list), `timeout` (seconds).
"""
import os
import re
import shlex
from typing import List, Optional

from .command import DEFAULT_TIMEOUT, CommandTransport


def _host_key_off(options: List[str]) -> bool:
    # ssh takes `Name=value`, `Name value` and a quoted value.
    joined = " ".join(str(o) for o in options).lower()
    return bool(re.search(r"""stricthostkeychecking[\s="']+(no|off)\b"""
                          r"""|userknownhostsfile[\s="']+(/dev/null|none)\b""", joined))


class SshTunnelTransport(CommandTransport):
    KIND = "ssh-tunnel"
    SETTINGS = frozenset({"ssh", "socket", "options", "timeout"})

    @classmethod
    def proves_identity(cls, spec) -> bool:
        return True

    @classmethod
    def validate(cls, spec, api: Optional[str]) -> List[str]:
        s = spec.settings
        errors = []
        if not s.get("ssh"):
            errors.append("transport.ssh: the ssh destination (user@host or an alias) is missing")
        elif str(s["ssh"]).startswith("-"):
            errors.append(f"transport.ssh: {s['ssh']} starts with '-'; ssh options go in "
                          "transport.options")
        sock = s.get("socket")
        if not sock:
            errors.append("transport.socket: the Gateway socket path on the Server is missing")
        elif not str(sock).startswith("/"):
            errors.append(f"transport.socket: {sock} must be an absolute path on the Server")
        options = s.get("options", [])
        if not isinstance(options, list) or not all(isinstance(o, str) for o in options):
            errors.append("transport.options: must be a list of strings")
        elif _host_key_off(options):
            errors.append("transport.options: turning host key checking off is refused; "
                          "accept the host key once with a plain ssh login")
        t = s.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
            errors.append("transport.timeout: must be a positive number of seconds")
        return errors

    def argv(self) -> List[str]:
        s = self.spec.settings
        options = [os.path.expanduser(o) if o.startswith("~") else o
                   for o in (s.get("options") or [])]
        return ["ssh", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes",
                *options, "-L", f"{{local_socket}}:{s['socket']}", "--", str(s["ssh"])]

    def command(self) -> str:
        # {local_socket} is filled in after quoting, inside the quotes; the
        # directory hfim makes holds no quote character.
        return "exec " + " ".join(shlex.quote(a) for a in self.argv())

    def ready_mode(self) -> str:
        return "socket"
