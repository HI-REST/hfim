# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline gates: PolarFire U54 injection via multi-cluster GDB.

These exercise GDBController.select_hart's `cluster` addressing without
launching QEMU. They assert:

  - cluster=0 (default) is byte-identical to the single-cluster path
         (plain `-thread-select K+1`, no add-inferior/attach).
  - cluster>0 emits `add-inferior; inferior N; attach N` exactly once
         per inferior, then selects `thread N.<hart+1>`; a second select on
         the same cluster does NOT re-attach.

The heterogeneous multi-cluster fact (E51 e-cluster + U54 u-cluster, each a
separate gdb inferior) and the manual dual-verified bit-flip are checked
live, separately.
"""

import pytest

from fim.core.gdb_controller import GDBController, GDBError


class _FakeGdb(GDBController):
    """Subclass overriding IO so select_hart is exercised offline.

    Captures every emitted command in `self.sent` and always reports
    success. Mirrors the single-cluster _FakeGdb but keeps the
    inferior-tracking state.
    """

    def __init__(self):
        self._gdbmi = object()          # non-None so _check_connected passes
        self.arch = "riscv64"
        self.sent = []
        self._attached_inferiors = {1}  # a fresh connection: only inferior 1

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        self.sent.append(command)
        return [{"type": "result", "message": "done", "payload": {}}]


class _SignedRegGdb(GDBController):
    """FakeGdb whose _execute_command returns a SIGNED-decimal register value,
    reproducing GDB's behaviour for a 64-bit GPR with bit 63 set. Used to check
    read_register normalizes to unsigned."""

    def __init__(self, signed_value):
        self._gdbmi = object()
        self.arch = "riscv64"
        self._valid_registers = self._ARCH_VALID_REGISTERS["riscv64"]
        self._float_registers = self._ARCH_FLOAT_REGISTERS.get("riscv64", set())
        self._signed_value = signed_value

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        # GDB prints the value as a signed decimal string.
        return [{"type": "result", "message": "done",
                 "payload": {"value": str(self._signed_value)}}]


class TestSignedRegisterNormalization:
    """A 64-bit register with bit 63 set reads back as unsigned.

    GDB reports register values as signed decimal, so a GPR holding e.g.
    0x8000000000000005 comes back as a negative int. read_register must
    normalize to the unsigned two's-complement value so read-modify-write
    bit-flips and the write_register [0, 2**64) range guard both work.
    """

    def test_bit63_set_reads_unsigned(self):
        # 0x8000000000000005 as signed 64-bit is negative.
        signed = 0x8000000000000005 - (1 << 64)  # the value GDB would print
        assert signed < 0
        g = _SignedRegGdb(signed)
        val = g.read_register("t0")
        assert val == 0x8000000000000005
        assert val >= 0

    def test_normalized_value_passes_write_guard(self):
        # The normalized read must be writable back (no range-guard raise).
        signed = 0xFFFFFFFFFFFFFFF6 - (1 << 64)
        g = _SignedRegGdb(signed)
        val = g.read_register("t4")
        assert val == 0xFFFFFFFFFFFFFFF6
        # write_register's guard is 0 <= value < 2**64 -> must accept it.
        assert 0 <= val < (1 << 64)

    def test_positive_value_unchanged(self):
        g = _SignedRegGdb(0x10000)
        assert g.read_register("t0") == 0x10000


class _TruncatingWriteGdb(GDBController):
    """FakeGdb that simulates the QEMU gdbstub RV32-truncation on writes:
    a 64-bit write comes back truncated to its low 32 bits. Used to check
    write_register's read-back verify raises."""

    def __init__(self, truncate=True):
        self._gdbmi = object()
        self.arch = "riscv64"
        self._valid_registers = self._ARCH_VALID_REGISTERS["riscv64"]
        self._float_registers = self._ARCH_FLOAT_REGISTERS.get("riscv64", set())
        self._truncate = truncate
        self._written = 0

    def _check_connected(self):
        return None

    def _execute_command(self, command, timeout=None):
        # capture the value on a `set $reg = N` write
        import re
        m = re.search(r"set \$\w+ = (\d+)", command)
        if m:
            self._written = int(m.group(1))
        return [{"type": "result", "message": "done", "payload": {}}]

    def read_register(self, reg_name):
        # emulate the truncation: return only the low 32 bits when truncating
        if self._truncate:
            return self._written & 0xFFFFFFFF
        return self._written


class TestWriteReadbackVerify:
    """write_register's read-back verify catches the RV32
    gdbstub truncation instead of silently applying a truncated no-op."""

    def test_truncated_write_raises(self):
        g = _TruncatingWriteGdb(truncate=True)
        # a value with bits >=32 set -> gdbstub would truncate -> must raise
        with pytest.raises(GDBError, match="not honored|truncation"):
            g.write_register("t0", 0x8000000000000005)

    def test_low_bits_write_ok(self):
        # a value entirely in the low 32 bits round-trips even under truncation
        g = _TruncatingWriteGdb(truncate=True)
        g.write_register("t0", 0x10008)  # no raise

    def test_full_width_ok_when_not_truncating(self):
        g = _TruncatingWriteGdb(truncate=False)
        g.write_register("t0", 0x8000000000000005)  # no raise, honored

    def test_verify_can_be_disabled(self):
        g = _TruncatingWriteGdb(truncate=True)
        # verify=False skips the read-back; no raise even though truncated
        g.write_register("t0", 0x8000000000000005, verify=False)


class TestSingleClusterNoOp:
    """cluster=0 keeps the single-cluster behaviour byte-identical."""

    def test_single_cluster_is_noop(self):
        g = _FakeGdb()
        g.select_hart(0)            # default cluster=0
        g.select_hart(1, cluster=0)  # explicit cluster=0
        # Exactly the single-cluster commands, nothing else: no add-inferior/attach.
        assert g.sent == ["-thread-select 1", "-thread-select 2"]
        assert all("add-inferior" not in c for c in g.sent)
        assert all("attach" not in c for c in g.sent)
        # No extra inferior was recorded as attached.
        assert g._attached_inferiors == {1}

    def test_negative_cluster_rejected(self):
        g = _FakeGdb()
        with pytest.raises(ValueError, match="cluster must be non-negative"):
            g.select_hart(0, cluster=-1)


class TestMultiClusterAttach:
    """Cluster>0 attaches the inferior once, then thread N.k."""

    def test_multicluster_attach_once(self):
        g = _FakeGdb()

        # First select in cluster 1 (u-cluster) -> inferior 2.
        # hart 0 in that cluster -> thread 2.1.
        g.select_hart(0, cluster=1)
        assert g.sent == [
            '-interpreter-exec console "add-inferior"',
            '-interpreter-exec console "inferior 2"',
            '-interpreter-exec console "attach 2"',
            '-interpreter-exec console "thread 2.1"',
        ]
        assert g._attached_inferiors == {1, 2}

        # Second select in the SAME cluster -> NO re-attach, just the
        # qualified thread select for hart 1 -> thread 2.2.
        g.sent.clear()
        g.select_hart(1, cluster=1)
        assert g.sent == ['-interpreter-exec console "thread 2.2"']
        assert all("attach" not in c for c in g.sent)

    def test_thread_id_is_1based_within_cluster(self):
        """hart K in cluster C -> thread (C+1).(K+1)."""
        g = _FakeGdb()
        g.select_hart(3, cluster=1)  # 4th U54 -> thread 2.4
        assert '-interpreter-exec console "thread 2.4"' in g.sent

    def test_second_cluster_attaches_independently(self):
        """Attaching cluster 2 does not depend on cluster 1 state."""
        g = _FakeGdb()
        g.select_hart(0, cluster=2)  # inferior 3
        assert '-interpreter-exec console "attach 3"' in g.sent
        assert g._attached_inferiors == {1, 3}
