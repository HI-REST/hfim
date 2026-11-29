# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""NVMain must receive the physical addresses gem5 issued.

Background. A hardcoded per-ISA offset subtracted in `nvmain_mem.cc`
before handing a request to NVMain sends RISC-V into the ARM branch, which
subtracts 0x8000_0000 from addresses that gem5 places near zero and
underflows in unsigned 64-bit arithmetic. The wrapped address still
decodes to a bank, so campaigns produce plausible per-bank counts and the
error stays silent.

These tests work on real NVMain pre-traces captured from live runs
(`PrintPreTrace true` in the .config), not on synthesised data. The
underflow fixture is the actual trace that exposed the bug.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "nvmain"

# A pre-trace line is: <cycle> <R|W> <0xADDR> <0xDATA?> ...
_TRACE_LINE = re.compile(r"^\s*(\d+)\s+([RW])\s+(0x[0-9a-fA-F]+)")

# Any 64-bit address this close to the top of the space is a borrowed
# subtraction, not a real physical address: no simulated device in this
# tree is exabytes wide.
UNDERFLOW_FLOOR = 0xFFFF_0000_0000_0000


def parse_pretrace(path: Path) -> list[tuple[int, str, int]]:
    """Return (cycle, op, address) for every request in an NVMain pre-trace."""
    out = []
    for line in path.read_text().splitlines():
        m = _TRACE_LINE.match(line)
        if m:
            out.append((int(m.group(1)), m.group(2), int(m.group(3), 16)))
    return out


def underflowed(addresses) -> list[int]:
    """Addresses that can only be the result of subtracting too much."""
    return [a for a in addresses if a >= UNDERFLOW_FLOOR]


class TestPretraceParser:
    def test_parses_the_captured_trace(self):
        trace = parse_pretrace(FIXTURES / "pretrace_riscv_underflow.nvt")
        assert len(trace) == 300, "fixture should hold 300 requests"
        cycle, op, addr = trace[0]
        assert (cycle, op, addr) == (0, "R", 0xFFFFFFFF80000440)

    def test_detector_is_not_vacuous(self):
        """A detector that never fires proves nothing. This one must fire."""
        trace = parse_pretrace(FIXTURES / "pretrace_riscv_underflow.nvt")
        bad = underflowed(a for _, _, a in trace)
        assert bad, "the underflow fixture must be flagged as underflowed"
        assert len(bad) == len(trace), (
            "every request in the underflow trace underflows; if this "
            "changes, the fixture was replaced with a fixed capture"
        )


class TestUnderflowArithmetic:
    """The exact arithmetic that produced the fixture, pinned down.

    Prove the addresses are a wrapped
    subtraction rather than merely 'suspicious looking'.
    """

    ARM_FIXUP = 0x8000_0000
    MASK64 = (1 << 64) - 1

    @pytest.mark.parametrize(
        "gem5_paddr,observed",
        [
            (0x440, 0xFFFFFFFF80000440),
            (0x480, 0xFFFFFFFF80000480),
            (0x70F00, 0xFFFFFFFF80070F00),
            (0x6BEC0, 0xFFFFFFFF8006BEC0),
        ],
    )
    def test_observed_equals_paddr_minus_arm_fixup(self, gem5_paddr, observed):
        assert (gem5_paddr - self.ARM_FIXUP) & self.MASK64 == observed


@pytest.mark.parametrize("name", ["pretrace_riscv_fixed.nvt"])
class TestPostFixTrace:
    """With correct addressing, NVMain sees what gem5 sent.

    Gated on the fixed capture existing. This is not a soft skip: the
    file is committed with the addressing code, so a missing file is a
    failure, and the failure message says so.
    """

    def test_fixed_capture_is_committed(self, name):
        path = FIXTURES / name
        assert path.exists(), (
            f"{name} missing. The addressing check needs a fixed "
            "pre-trace captured from a live run and committed here."
        )

    def test_no_address_underflows(self, name):
        path = FIXTURES / name
        if not path.exists():
            pytest.fail(f"{name} missing; see test_fixed_capture_is_committed")
        trace = parse_pretrace(path)
        assert trace, "fixed trace parsed empty"
        bad = underflowed(a for _, _, a in trace)
        assert not bad, (
            f"{len(bad)} of {len(trace)} addresses still underflow, "
            f"first={hex(bad[0])}. The fixup is not identity for RISC-V."
        )

    def test_addresses_fit_the_device(self, name):
        """Every address must land inside the 4 GB device the config models."""
        path = FIXTURES / name
        if not path.exists():
            pytest.fail(f"{name} missing; see test_fixed_capture_is_committed")
        trace = parse_pretrace(path)
        device_bytes = 4 * 1024**3
        too_big = [a for _, _, a in trace if a >= device_bytes]
        assert not too_big, (
            f"{len(too_big)} addresses fall outside the modelled device, "
            f"first={hex(too_big[0])}"
        )
