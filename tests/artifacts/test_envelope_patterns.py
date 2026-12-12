# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Envelope's Record names the sp-write patterns its probes used, where
they differ from the first release's. An AArch64 envelope, or one of a
RISC-V program whose ISA does not rule out Zcmp, measured with the older
patterns can be too shallow, so it is measured again; a RISC-V program
without Zcmp keeps its key and its envelope."""

from pathlib import Path

from fim.core.artifacts.records import ENVELOPE_VERSION, InputFingerprint, InputRecord

FIB = Path(__file__).resolve().parents[1] / "fixtures" / "ovp" / "fibonacci_riscv64.elf"


def _first_release_key(golden_key):
    fps = (InputFingerprint("measurement", "stack_envelope", "sp-write-probes"),
           InputFingerprint("measurement", "envelope_version", str(ENVELOPE_VERSION)))
    return InputRecord("envelope", fps, golden_key).key


def _envelope(sdk, elf_bytes):
    sdk.campaign(target_types=["memory"], section=".stack-live", injection_mode="icount",
                 num_cores=1, qemu_machine="virt", target_registers=None)
    elf = sdk.root / sdk.elf
    elf.parent.mkdir(parents=True, exist_ok=True)
    elf.write_bytes(elf_bytes)
    svc, req = sdk.svc(), sdk.request()
    golden = svc.record("golden", req)
    return golden.key, svc.record("envelope", req)


def _fib():
    return open(FIB, "rb").read()


def test_a_riscv_program_without_zcmp_keeps_its_envelope_key(sdk):
    golden, envelope = _envelope(sdk, _fib())
    assert envelope.key == _first_release_key(golden)


def test_an_aarch64_envelope_is_measured_again(sdk):
    data = bytearray(_fib())
    data[0x12:0x14] = (0xB7).to_bytes(2, "little")       # EM_AARCH64
    golden, envelope = _envelope(sdk, bytes(data))
    assert envelope.key != _first_release_key(golden)
    assert ("sp_probe_patterns", "aarch64-1") in {(f.name, f.value) for f in envelope.fingerprints}


def test_a_riscv_program_that_may_use_zcmp_is_measured_again(sdk):
    golden, envelope = _envelope(sdk, _fib()[:64])        # no .riscv.attributes
    assert envelope.key != _first_release_key(golden)
