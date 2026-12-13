# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gdb or QEMU crash leaves no core file in the Run Tree."""
import subprocess
import sys

import pytest

resource = pytest.importorskip("resource")


def test_children_start_with_no_core_dumps():
    code = ("import resource, subprocess;"
            "from fim.utils.coredump import disable_core_dumps;"
            "_, hard = resource.getrlimit(resource.RLIMIT_CORE);"
            "disable_core_dumps();"
            "assert resource.getrlimit(resource.RLIMIT_CORE) == (0, hard);"
            "print(subprocess.run(['sh', '-c', 'ulimit -c'], capture_output=True,"
            " text=True).stdout.strip())")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "0"


def test_gdb_and_qemu_spawn_after_it():
    from pathlib import Path
    import fim.core.gdb_controller as g
    import fim.core.qemu_controller as q
    src = Path(g.__file__).read_text()
    assert src.index("disable_core_dumps()") < src.index("GdbController(command=")
    src = Path(q.__file__).read_text()
    assert src.index("disable_core_dumps()") < src.index("self._process = subprocess.Popen(")
