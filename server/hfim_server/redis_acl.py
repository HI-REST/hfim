# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Per-student redis ACL users.

Every student's gateway and workers share one redis. The shared password let
any student XDEL or XACK another student's jobs, XADD fake frames into their
results stream, and read those results. Job signing (jobsig) stops a forged
job from running, but not any of that. So each student gets a redis ACL user
fim-<student> that can reach only that student's two streams and only with
the commands hfim_server actually issues. The consumer group lives inside the
jobs stream, so it needs no key pattern of its own.

This module is the single source of truth for those rules: add-user.sh pipes
the output of `python -m hfim_server.redis_acl setuser <student> <pwfile>`
into redis-cli, and the tests run the whole worker/gateway cycle under a user
built from the same rules, so a command added to the code without being added
here fails a test instead of failing live with NOPERM.

    python -m hfim_server.redis_acl setuser <student> <password_file>
    python -m hfim_server.redis_acl deluser <student>

Both print one redis command line on stdout. The password never appears in
it: the rule carries its SHA-256 (the `#<hash>` form), and redis-cli reads the
line from stdin, so neither the password nor the hash lands in any argv.

The managed Redis of `hfim server install` (the fim-redis container) is
configured from here too:

    python -m hfim_server.redis_acl conf                    # the redis.conf
    python -m hfim_server.redis_acl seed <admin_password_file>
                                                            # the aclfile seed line

redis loads its users from /data/users.acl, so the ACL users that
fim-redis-acl.sh adds survive a restart (ACL SAVE). The seed holds the
default (admin) user with the SHA-256 of the Admin Secret: an aclfile without
a default user makes redis recreate it with no password.
"""
import hashlib
import re
import sys
from typing import List

from hfim_server.worker.agent import queue_names

# Every redis command hfim_server issues as a student, and nothing else:
#   ping             - gateway / TCP server preflight
#   client|setinfo   - redis-py's connect handshake (it ignores a refusal, but
#                      a refusal still lands in ACL LOG as noise)
#   multi exec discard - the expander's pipelined XADD batches are MULTI/EXEC
#   xadd             - enqueue, per-line results frames, done frames
#   xread            - the gateway and TCP server tail the results stream
#   xreadgroup xack  - the worker's consume / acknowledge cycle
#   xautoclaim       - reclaiming jobs a dead worker abandoned
#   xclaim           - the running-job heartbeat (JUSTID)
#   xpending         - delivery count for poison-job detection
#   xgroup|create    - the worker creates its group (MKSTREAM) on start
#   xinfo|consumers  - the preflight's live-worker check
#   xinfo|groups     - /healthz: queued (lag) and running (pending) Jobs
# Deliberately absent: XDEL, XTRIM, XSETID, the other XGROUP subcommands,
# DEL, KEYS/SCAN, and every admin command.
ACL_COMMANDS = (
    "ping",
    "client|setinfo",
    "multi",
    "exec",
    "discard",
    "xadd",
    "xread",
    "xreadgroup",
    "xack",
    "xautoclaim",
    "xclaim",
    "xpending",
    "xgroup|create",
    "xinfo|consumers",
    "xinfo|groups",
)

# The redis.conf of the managed Redis:
# users from an aclfile in the data directory, append-only persistence, no
# RDB snapshots, loopback only.
REDIS_CONF = (
    "bind 127.0.0.1\n"
    "port 6379\n"
    "protected-mode yes\n"
    "aclfile /data/users.acl\n"
    "appendonly yes\n"
    "appendfsync everysec\n"
    'save ""\n'
    "dir /data\n"
)


def seed_line(admin_password: str) -> str:
    """The aclfile line of the default (admin) user."""
    digest = hashlib.sha256(admin_password.encode()).hexdigest()
    return f"user default on #{digest} ~* &* +@all"

# A namespace becomes part of a redis key glob, so glob metacharacters
# (* ? [ ]) or whitespace in it would widen or break the pattern. Linux user
# names never contain them; anything that does is refused.
_NS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def validate_ns(ns: str) -> str:
    if not _NS_RE.match(ns or ""):
        raise ValueError(f"invalid student namespace for a redis ACL: {ns!r}")
    return ns


def acl_username(ns: str) -> str:
    return f"fim-{validate_ns(ns)}"


def key_patterns(ns: str) -> List[str]:
    jobs, results, _group = queue_names(validate_ns(ns))
    return [jobs, results]


def acl_rules(ns: str, password: str) -> List[str]:
    """ACL SETUSER rules for student ns. `reset` first, so re-running on an
    existing user replaces its old rules (and old password) instead of adding
    to them."""
    digest = hashlib.sha256(password.encode()).hexdigest()
    return (["reset", "on", f"#{digest}", "resetchannels"]
            + [f"~{k}" for k in key_patterns(ns)]
            + ["-@all"]
            + [f"+{c}" for c in ACL_COMMANDS])


def setuser_command(ns: str, password: str) -> List[str]:
    return ["ACL", "SETUSER", acl_username(ns)] + acl_rules(ns, password)


def main(argv: List[str]) -> int:
    if len(argv) == 3 and argv[0] == "setuser":
        with open(argv[2]) as fh:
            password = fh.read().strip()
        if not password:
            print(f"empty password file: {argv[2]}", file=sys.stderr)
            return 2
        print(" ".join(setuser_command(argv[1], password)))
        return 0
    if len(argv) == 2 and argv[0] == "deluser":
        print(f"ACL DELUSER {acl_username(argv[1])}")
        return 0
    if len(argv) == 1 and argv[0] == "conf":
        sys.stdout.write(REDIS_CONF)
        return 0
    if len(argv) == 2 and argv[0] == "seed":
        with open(argv[1]) as fh:
            password = fh.read().strip()
        if not password:
            print(f"empty password file: {argv[1]}", file=sys.stderr)
            return 2
        print(seed_line(password))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
