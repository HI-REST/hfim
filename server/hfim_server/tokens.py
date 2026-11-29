# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Access Tokens of the Public Endpoint, stored hashed.

    hfim-server token issue NAME     print a new token for the Member NAME, once
    hfim-server token revoke NAME    remove every token of NAME
    hfim-server token list           the Members with a token, and when

The file is FIM_ENDPOINT_TOKENS (default /etc/hfim/endpoint/tokens.json),
mode 0600, owned by the Server administration. It holds only the sha256 of
each token, never the token.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from typing import Dict, List, Optional

DEFAULT_PATH = "/etc/hfim/endpoint/tokens.json"
NAME = re.compile(r"^[a-z][a-z0-9]{1,30}$")


def path() -> str:
    return os.environ.get("FIM_ENDPOINT_TOKENS", "").strip() or DEFAULT_PATH


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def load(file: Optional[str] = None) -> List[Dict]:
    try:
        with open(file or path()) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    return [t for t in (data.get("tokens") or []) if isinstance(t, dict)]


def save(tokens: List[Dict], file: Optional[str] = None) -> None:
    file = file or path()
    os.makedirs(os.path.dirname(file), exist_ok=True)
    tmp = f"{file}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"version": 1, "tokens": tokens}, fh, indent=2)
    os.replace(tmp, file)


def member_of(token: str, tokens: List[Dict]) -> Optional[str]:
    want = digest(token)
    for t in tokens:
        if hmac.compare_digest(str(t.get("sha256", "")), want):
            return str(t.get("member"))
    return None


def issue(member: str, file: Optional[str] = None) -> str:
    if not NAME.match(member):
        raise ValueError(f"{member!r} is not a Member name (^[a-z][a-z0-9]{{1,30}}$)")
    token = "hfim_" + secrets.token_urlsafe(32)
    tokens = load(file)
    tokens.append({"member": member, "sha256": digest(token), "issued": int(time.time())})
    save(tokens, file)
    return token


def revoke(member: str, file: Optional[str] = None) -> int:
    tokens = load(file)
    keep = [t for t in tokens if t.get("member") != member]
    save(keep, file)
    return len(tokens) - len(keep)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "token":
        verb, rest = args[1], args[2:]
        try:
            if verb == "issue" and len(rest) == 1:
                print(issue(rest[0]))
                return 0
            if verb == "revoke" and len(rest) == 1:
                print(f"revoked {revoke(rest[0])} token(s) of {rest[0]}")
                return 0
            if verb == "list" and not rest:
                for t in load():
                    print(f"{t.get('member')}  issued {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t.get('issued', 0)))}Z")
                return 0
        except ValueError as e:
            print(f"hfim-server: {e}", file=sys.stderr)
            return 2
    print("usage: hfim-server token issue NAME | token revoke NAME | token list",
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
