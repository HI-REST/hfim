# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The disposable host guard of the tests that wipe a Server.

The live provision tests (tests/provision/live) and the loopback tests
(tests/remote/loopback) delete the fim-* containers, compose projects and
accounts of the machine they run on, and /etc/hfim, /opt/hfim, /srv/hfim and
/var/lib/hfim. On a real Server that is the Server. They run only on a
machine marked disposable by root: the file /etc/hfim-disposable-host,
a regular file owned by root that nobody else can write. The Test Host
image (tests/provision/host/Dockerfile) creates it.

An environment variable is not enough: it is copied from one shell to the
next without a thought, and HFIM_TEST_EVIDENCE set to a writable directory
was all it took to bring a real Server down. The marker has no override, not even for tests: the unit tests of
the guard (tests/test_disposable_host.py) replace MARKER or ROOT_UID.

Every site that deletes Server state calls disposable_host_refusal() before
its first command: require_disposable_host() raises, skip_unless_disposable_host()
skips the test.
"""

import os
import stat
from pathlib import Path
from typing import Optional

MARKER = Path("/etc/hfim-disposable-host")
ROOT_UID = 0

HOW_TO_MARK = (
    "Run these tests in the Test Host, whose image creates the marker:\n"
    "  tests/provision/live/run-in-host.sh pytest tests/provision/live\n"
    "(HFIM_TEST_RESET=1 restarts a Test Host started from an older image without it).\n"
    "Only on a machine you are willing to wipe, mark it disposable as root:\n"
    "  install -m 0644 -o root -g root /dev/null " + str(MARKER)
)


class NotDisposableHost(RuntimeError):
    """A Server reset was asked for on a machine not marked disposable."""


def _marker_problem(marker: Path) -> Optional[str]:
    try:
        st = os.lstat(marker)
    except FileNotFoundError:
        return f"{marker} does not exist"
    except OSError as exc:
        return f"{marker} cannot be read ({exc.strerror})"
    if not stat.S_ISREG(st.st_mode):
        return f"{marker} is not a regular file"
    if st.st_uid != ROOT_UID:
        return f"{marker} is owned by uid {st.st_uid}, not by root"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return f"{marker} is writable by others (mode {stat.S_IMODE(st.st_mode):04o})"
    return None


def disposable_host_refusal(what: str) -> Optional[str]:
    """None on a machine marked disposable, else why the caller must not
    run: what it would delete and how to mark a machine disposable."""
    problem = _marker_problem(MARKER)
    if problem is None:
        return None
    return (f"refused: this machine is not marked disposable: {problem}.\n"
            f"These tests would delete {what}.\n{HOW_TO_MARK}")


def require_disposable_host(what: str) -> None:
    """Raise NotDisposableHost unless the machine is marked disposable."""
    refusal = disposable_host_refusal(what)
    if refusal:
        raise NotDisposableHost(refusal)


def skip_unless_disposable_host(what: str) -> None:
    """Skip the calling test or fixture unless the machine is marked disposable."""
    refusal = disposable_host_refusal(what)
    if refusal:
        import pytest
        pytest.skip(refusal)
