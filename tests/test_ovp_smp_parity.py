# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""QEMU SMP / OVP breakpoint parity, offline: the shared witness and the
QEMU paths the comparison rests on. Nothing here runs a simulator."""
from fim.core.artifacts.hashing import elf_image_fingerprint
from fim.utils.elf_parser import ELFParser
from tests.ovp_support import FIX, ROOT

ELF = FIX / "smwitness" / "smwitness.elf"
IMAGE = "elf-image-v1:a7211f3e5a75f9788ba350e484a47a77fed1233c0052000926b86dcaad9002fc"


def test_shared_witness():
    """The witness's loaded image is the one both private
    templates build (elf-image-v1); probe0 lies in hart 0's code and probe1 in
    hart 1's, each reached by one hart only; the two per-visit blocks of obs
    (32 bytes each) fit QEMU's 64-byte record_at_injection read; the map is
    [1, 0]."""
    assert elf_image_fingerprint(ELF) == IMAGE
    p = ELFParser(str(ELF))
    sym = {n: p.get_symbol_address(n) for n in ("_start", "probe0", "tail0", "probe1", "tail1",
                                                "fim_init", "fim_exit")}
    assert sym["_start"] < sym["probe0"] < sym["tail0"] < sym["probe1"] < sym["tail1"] < sym["fim_init"]
    addr, size, _ = p.get_object_symbol("obs")
    assert size == 96                                   # obs[0..7] = the first 64 bytes
    _, msize, _ = p.get_object_symbol("fim_cpu_hart")
    assert msize == 8


def test_qemu_paths_the_comparison_rests_on():
    """QEMU's memory fault reads back by
    GDB only with verify_injection (a mismatch fails the injection), so its
    faulty_value is the readback then; its controller accepts a stop up to 4
    bytes from the pc (the checker requires equality); marker_readback reads
    a witness at the stop before the flip, at most 64 bytes, with the
    requested pc and hit_instance copied in (K is read from the bytes); a
    breakpoint miss redraws the pc and K (rows stay within the visits)."""
    mc = (ROOT / "fim" / "campaigns" / "memory_campaign.py").read_text()
    v = mc[mc.index("if self.fault_plan.verify_injection:"):]
    v = v[:v.index("return (original_value, faulty_value, bit_position)")]
    assert "readback_bytes = self.gdb.read_memory(address" in v and "Injection verification failed" in v
    bc = (ROOT / "fim" / "campaigns" / "base_campaign.py").read_text()
    assert "abs(actual_pc - target_address) > 4" in bc
    mr = bc[bc.index("def _record_marker_readback("):]
    mr = mr[:mr.index("\n    def ", 10)]
    assert "if size > 64:" in mr and "name, target_pc, hit_instance, size" in mr
    assert "max_bp_retries = 10 if injection_mode == \"breakpoint\" else 0" in bc
