# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5 writes exactly the bytes of a memory fault.

Compiles FIMController::injectMemoryFault and the functions it calls from
the hfim-sim-gem5 checkout (HFIM_SIM_GEM5, or a sibling checkout) against
small stand-ins for gem5's memory and RNG, runs it, and checks what changed
in memory and what the report says against the core's own check
(gem5_simulator.check_injection_report). Skips without the checkout, a
checkout that predates --fault-size, or a C++ compiler.
"""

import json
import shutil
import subprocess

import pytest

from fim.core.gem5_controller import FaultSpec
from fim.core.gem5_simulator import check_injection_report
from fim.core.simulator_manifest import find_package_source

PKG = find_package_source()
CC = PKG / "integration" / "simobjects-fim" / "fim" / "fim_controller.cc" if PKG else None
CXX = shutil.which("clang++") or shutil.which("g++")
pytestmark = pytest.mark.skipif(
    CC is None or CXX is None or "memoryFaultBytes" not in CC.read_text(),
    reason="needs an hfim-sim-gem5 checkout with --fault-size and a C++ compiler",
)

MEMORY = 4096

HARNESS = r"""
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <iostream>
#include <memory>
#include <string>
using Addr = uint64_t;
#define DPRINTF(...) ((void)0)
#define warn(...) ((void)0)
uint64_t curTick() { return 100; }
std::string csprintf(const char *fmt, uint64_t v) {
    char buf[64]; snprintf(buf, sizeof buf, fmt, (unsigned long)v); return buf;
}
uint8_t bytes[MEMORY] = {};
struct ThreadContext {};
struct CPU { ThreadContext *getContext(int) { return nullptr; } };
struct SETranslatingPortProxy {
    enum Mode { Always };
    SETranslatingPortProxy(ThreadContext *, Mode) {}
    void readBlob(Addr a, void *b, int n) { memcpy(b, bytes + a, n); }
    void writeBlob(Addr a, const void *b, int n) { memcpy(bytes + a, b, n); }
};
struct AddrRange { Addr start() { return 0; } Addr size() { return MEMORY; } };
struct Request {
    enum { funcRequestorId };
    Addr addr; int size;
    Request(Addr a, int n, int, int) : addr(a), size(n) {}
};
enum class MemCmd { ReadReq, WriteReq };
struct Packet {
    std::shared_ptr<Request> req; MemCmd cmd; uint8_t *data = nullptr;
    Packet(std::shared_ptr<Request> r, MemCmd c) : req(r), cmd(c) {}
    void dataStatic(uint8_t *v) { data = v; }
};
using PacketPtr = Packet *;
struct Memory {
    AddrRange getAddrRange() { return {}; }
    void functionalAccess(PacketPtr p) {
        if (p->cmd == MemCmd::ReadReq) memcpy(p->data, bytes + p->req->addr, p->req->size);
        else memcpy(bytes + p->req->addr, p->data, p->req->size);
    }
};
// The random draw takes the last slot, the one closest to the range end.
struct { void init(uint32_t) {} template <typename T> T random(T lo, T hi) { return hi; } } random_mt;
struct FIMController {
    Memory *mem; CPU *cpu;
    std::string faultType = "memory", faultModel, targetName, outputFile, maskSource = "explicit";
    uint64_t faultMask, committedInsts, injectAtInstruction, warmupInstructions = 0;
    uint64_t fimInitIcount = 0, fimExitIcount = 0;
    int faultSize = 0;
    bool injected = false;
    struct { uint64_t faultsInjected = 0, instrAtInjection = 0, tickAtInjection = 0; } stats;
    void injectMemoryFault();
    int memoryFaultBytes() const;
    uint64_t applyFaultModel(uint64_t, uint64_t) const;
    uint8_t applyFaultModelByte(uint8_t, uint8_t) const;
    void writeReport(const std::string &, uint64_t, uint64_t) const;
};
"""

MAIN = r"""
int main(int argc, char **argv) {
    for (int i = 0; i < MEMORY; i++) bytes[i] = (uint8_t)(i * 37 + 11);
    uint8_t before[MEMORY]; memcpy(before, bytes, MEMORY);
    Memory mem; CPU cpu; FIMController c; c.mem = &mem; c.cpu = &cpu;
    c.outputFile = argv[1]; c.targetName = argv[2]; c.faultMask = std::stoull(argv[3]);
    c.injectAtInstruction = c.committedInsts = std::stoull(argv[4]);
    c.faultModel = argv[5]; c.faultSize = std::stoi(argv[6]);
    c.injectMemoryFault();
    std::cout << "[";
    bool first = true;
    for (int i = 0; i < MEMORY; i++) if (bytes[i] != before[i]) {
        std::cout << (first ? "" : ",") << i; first = false;
    }
    std::cout << "]" << std::endl;
}
"""


@pytest.fixture(scope="module")
def injector(tmp_path_factory):
    src = CC.read_text()
    unit = HARNESS.replace("MEMORY", str(MEMORY))
    for name in ("injectMemoryFault", "memoryFaultBytes", "applyFaultModel",
                 "applyFaultModelByte", "writeReport"):
        i = src.index("FIMController::" + name + "(")
        unit += src[src.rfind("\n", 0, i - 1) + 1:src.index("\n}", i) + 2] + "\n"
    unit += MAIN.replace("MEMORY", str(MEMORY))
    root = tmp_path_factory.mktemp("native")
    (root / "inject.cc").write_text(unit)
    exe = root / "inject"
    subprocess.run([CXX, "-std=c++17", str(root / "inject.cc"), "-o", str(exe)], check=True)

    def run(target, mask, size, model="bit_flip"):
        out = root / f"run-{target or 'random'}-{mask}-{size}"
        out.mkdir()
        changed = subprocess.run(
            [str(exe), str(out / "injection_report.json"), target, str(mask), "100",
             model, str(size)], check=True, capture_output=True, text=True).stdout
        pending = FaultSpec(target_type="memory", target_name=target, fault_model=model,
                            fault_mask=mask, instruction_count=100, fault_size=size)
        report = json.loads((out / "injection_report.json").read_text())
        return json.loads(changed), report, check_injection_report(pending, str(out))

    return run


@pytest.mark.parametrize("size,bit", [(1, 3), (2, 13), (4, 25), (8, 50)])
def test_a_targeted_fault_changes_only_its_access(injector, size, bit):
    changed, report, verdict = injector("0x100", 1 << bit, size)
    assert changed == [0x100 + bit // 8]
    assert verdict is None
    assert int(report["original_value"], 0) ^ int(report["faulty_value"], 0) == 1 << bit


@pytest.mark.parametrize("size,bit", [(1, 7), (4, 9), (8, 63)])
def test_the_random_fallback_writes_an_aligned_word_of_the_access(injector, size, bit):
    changed, report, verdict = injector("", 1 << bit, size)
    word = (MEMORY // size - 1) * size        # the stub RNG takes the last word
    assert changed == [word + bit // 8]
    assert verdict is None


def test_without_a_size_the_legacy_widths_stay(injector):
    # A launcher that predates --fault-size: 8 bytes at a named target.
    changed, _, _ = injector("0x100", 1 << 50, 0)
    assert changed == [0x106]
