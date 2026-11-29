# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""No core dumps from the processes an injection starts.

gdb-multiarch can segfault while it is torn down after a timed-out
injection. Where the kernel's core_pattern is the plain `core` (the lab server
Server's), the crash leaves a core.<pid> of about 550 MB in the working
directory, which is a Run Tree on a Server. The result is not affected;
the file is. The soft limit is set to 0 in this process, so gdb and QEMU
inherit it; the hard limit stays, so a person who wants a core can raise
it again.
"""

try:
    import resource
except ImportError:  # not on Windows
    resource = None


def disable_core_dumps() -> None:
    if resource is None:
        return
    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    except (ValueError, OSError):
        pass
