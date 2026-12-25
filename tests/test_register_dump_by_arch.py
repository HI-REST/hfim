# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""dump_all_registers reads the registers the architecture has.

It read x0..x31 on every one: on Arm each name was refused, so registers.json
held 32 placeholders, and on AArch64 x31 was one and sp was missing.
"""

from unittest.mock import MagicMock

import pytest

from fim.core.gdb_controller import GDBController

XN = [f"x{i}" for i in range(32)]


def _dump(arch):
    """The dump and the registers GDB was asked for; each answers its order."""
    gdb = GDBController(gdb_binary="/usr/bin/gdb", arch=arch)
    gdb._connected, gdb._gdbmi = True, MagicMock()
    asked = []

    def answer(command, timeout=None):
        asked.append(command.rsplit("$", 1)[1])
        return [{"type": "result", "message": "done", "payload": {"value": str(len(asked))}}]

    gdb._execute_command = answer
    return gdb.dump_all_registers("injection_point"), asked


@pytest.mark.parametrize("arch, names, asked", [
    ("riscv64", XN, XN),
    ("aarch64", XN[:31] + ["sp"], XN[:31] + ["sp"]),
    ("arm", [f"r{i}" for i in range(16)], [f"r{i}" for i in range(13)] + ["sp", "lr", "pc"]),
])
def test_the_dump_has_the_registers_of_the_architecture(arch, names, asked):
    dump, sent = _dump(arch)
    assert list(dump) == ["timestamp", "capture_point", "pc"] + names
    assert sent == ["pc"] + asked
    # pc is the first answer, then each register in order, as 16 hex digits
    assert [dump[n] for n in ["pc"] + names] == [f"0x{i:016x}" for i in range(1, len(names) + 2)]
