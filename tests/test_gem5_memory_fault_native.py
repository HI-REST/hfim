# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5 writes exactly the bytes of a memory fault.

Compiles FIMController's memory-fault code from the hfim-sim-gem5 checkout
(HFIM_SIM_GEM5, or a sibling checkout) against small stand-ins for gem5's
memory and RNG: injectMemoryFault and the functions it calls, the
constructor's fallback mask draw and the memory checks of init(). The
stand-ins record every read and write (address and length), so a test sees
what the injector touched, not only which bytes ended up different; the
report it writes goes through the core's own integrity check
(injection_integrity.report_rejection). Skips without the checkout, a
checkout that predates --fault-size, or a C++ compiler.
"""

import json
import shutil
import subprocess

import pytest

from fim.core.gem5_controller import FaultSpec
from fim.core.injection_integrity import report_rejection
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
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>
using Addr = uint64_t;
#define DPRINTF(...) ((void)0)
#define warn(...) ((void)0)
#define fatal_if(cond, ...) do { if (cond) { std::cout << "fatal" << std::endl; std::exit(3); } } while (0)
uint64_t curTick() { return 100; }
std::string csprintf(const char *fmt, uint64_t v) {
    char buf[64]; snprintf(buf, sizeof buf, fmt, (unsigned long)v); return buf;
}
uint8_t bytes[MEMORY] = {};
Addr rangeStart = 0, rangeSize = MEMORY;
std::ostringstream accesses;
bool firstAccess = true;
// Record an access; copy only what lies inside the stand-in memory.
void access(const char *kind, Addr a, int n, void *b, bool write) {
    accesses << (firstAccess ? "" : ",") << "[\"" << kind << "\"," << a << "," << n << "]";
    firstAccess = false;
    if (a + n < a || a + n > MEMORY) return;
    if (write) memcpy(bytes + a, b, n); else memcpy(b, bytes + a, n);
}
struct ThreadContext {};
struct CPU { ThreadContext *getContext(int) { return nullptr; } };
struct SETranslatingPortProxy {
    enum Mode { Always };
    SETranslatingPortProxy(ThreadContext *, Mode) {}
    void readBlob(Addr a, void *b, int n) { access("r", a, n, b, false); }
    void writeBlob(Addr a, const void *b, int n) { access("w", a, n, (void *)b, true); }
};
struct AddrRange { Addr start() { return rangeStart; } Addr size() { return rangeSize; } };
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
        bool write = p->cmd == MemCmd::WriteReq;
        access(write ? "w" : "r", p->req->addr, p->req->size, p->data, write);
    }
};
// The random draw takes the highest value, or the lowest with pickLow.
bool pickLow = false;
struct { void init(uint32_t) {} template <typename T> T random(T lo, T hi) { return pickLow ? lo : hi; } } random_mt;
struct FIMController {
    static constexpr int REGISTER_WIDTH_BITS = 64;
    static constexpr int BYTE_WIDTH_BITS = 8;
    Memory *mem; CPU *cpu;
    std::string faultType = "memory", faultModel, targetName, outputFile, maskSource = "explicit";
    uint64_t faultMask, committedInsts, injectAtInstruction, warmupInstructions = 0;
    uint64_t fimInitIcount = 0, fimExitIcount = 0;
    int faultSize = 0;
    bool injected = false;
    struct { uint64_t faultsInjected = 0, instrAtInjection = 0, tickAtInjection = 0; } stats;
    void injectMemoryFault();
    void drawMask();
    void checkMemory();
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
    std::string mode = argv[1];
    c.outputFile = argv[2]; c.targetName = argv[3]; c.faultMask = std::stoull(argv[4]);
    c.injectAtInstruction = c.committedInsts = std::stoull(argv[5]);
    c.faultModel = argv[6]; c.faultSize = std::stoi(argv[7]);
    rangeStart = std::stoull(argv[8]); rangeSize = std::stoull(argv[9]);
    pickLow = std::string(argv[10]) == "low";
    if (mode == "draw") { c.drawMask(); std::cout << c.faultMask << std::endl; return 0; }
    if (mode == "check") { c.checkMemory(); std::cout << "ok" << std::endl; return 0; }
    c.injectMemoryFault();
    std::cout << "{\"injected\":" << (c.injected ? "true" : "false") << ",\"changed\":[";
    bool first = true;
    for (int i = 0; i < MEMORY; i++) if (bytes[i] != before[i]) {
        std::cout << (first ? "" : ",") << i; first = false;
    }
    std::cout << "],\"accesses\":[" << accesses.str() << "]}" << std::endl;
}
"""


def _block(src, opener):
    """The text of the 4-space-indented block that starts with `opener`."""
    i = src.index(opener)
    return src[i:src.index("\n    }\n", i) + len("\n    }\n")]


@pytest.fixture(scope="module")
def injector(tmp_path_factory):
    src = CC.read_text()
    unit = HARNESS.replace("MEMORY", str(MEMORY))
    for name in ("injectMemoryFault", "memoryFaultBytes", "applyFaultModel",
                 "applyFaultModelByte", "writeReport"):
        i = src.index("FIMController::" + name + "(")
        unit += src[src.rfind("\n", 0, i - 1) + 1:src.index("\n}", i) + 2] + "\n"
    # The constructor's fallback draw and init()'s memory checks, as they are.
    unit += ("void FIMController::drawMask() {\n"
             + _block(src, "    if (faultMask == 0) {\n        maskSource") + "}\n")
    unit += ("void FIMController::checkMemory() {\n"
             + _block(src, '    if (faultType == "memory") {\n        fatal_if(!mem') + "}\n")
    unit += MAIN.replace("MEMORY", str(MEMORY))
    root = tmp_path_factory.mktemp("native")
    (root / "inject.cc").write_text(unit)
    exe = root / "inject"
    subprocess.run([CXX, "-std=c++17", str(root / "inject.cc"), "-o", str(exe)], check=True)
    runs = iter(range(10 ** 6))

    def run(mode, target, mask, size, model="bit_flip", start=0, length=MEMORY, pick="high"):
        out = root / f"run-{next(runs)}"
        out.mkdir()
        proc = subprocess.run(
            [str(exe), mode, str(out / "injection_report.json"), target, str(mask), "100",
             model, str(size), str(start), str(length), pick],
            capture_output=True, text=True)
        if mode != "inject":
            return proc.stdout.strip()
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        report_path = out / "injection_report.json"
        report = json.loads(report_path.read_text()) if report_path.exists() else None
        pending = FaultSpec(target_type="memory", target_name=target, fault_model=model,
                            fault_mask=mask, instruction_count=100, fault_size=size or None)
        result["report"] = report
        result["verdict"] = report_rejection(pending, report) if report else None
        return result

    return run


@pytest.mark.parametrize("size,bit", [(1, 3), (2, 13), (4, 25), (8, 50)])
def test_a_targeted_fault_reads_and_writes_only_its_access(injector, size, bit):
    r = injector("inject", "0x100", 1 << bit, size)
    assert r["accesses"] == [["r", 0x100, size], ["w", 0x100, size]]
    assert r["changed"] == [0x100 + bit // 8]
    assert r["report"]["fault_size"] == size
    assert r["verdict"] is None
    assert int(r["report"]["original_value"], 0) ^ int(r["report"]["faulty_value"], 0) == 1 << bit


@pytest.mark.parametrize("size,bit", [(1, 7), (4, 9), (8, 63)])
def test_the_random_fallback_writes_an_aligned_word_of_the_access(injector, size, bit):
    r = injector("inject", "", 1 << bit, size)
    word = (MEMORY // size - 1) * size        # the stub RNG takes the last word
    assert r["accesses"] == [["r", word, size], ["w", word, size]]
    assert r["changed"] == [word + bit // 8]
    assert r["verdict"] is None


@pytest.mark.parametrize("start,length,pick,expect", [
    (1, 2, "low", None),          # ends before the first aligned word (4)
    (1, 3, "low", None),          # reaches 4 but holds no whole word
    (1, 1, "high", None),         # shorter than one access
    (0, 3, "high", None),         # aligned start, shorter than the access
    (1, 7, "low", 4),             # one whole word: [4, 8)
    (1, 7, "high", 4),
    (2, 14, "high", 12),          # last whole word before 16
    (4, 4, "low", 4),             # exactly one aligned word
])
def test_the_random_fallback_stays_inside_a_short_or_unaligned_range(injector, start, length,
                                                                     pick, expect):
    r = injector("inject", "", 1 << 9, 4, start=start, length=length, pick=pick)
    if expect is None:
        assert r["accesses"] == [] and not r["injected"] and r["report"] is None, r
    else:
        assert r["accesses"] == [["r", expect, 4], ["w", expect, 4]], r
        assert start <= expect and expect + 4 <= start + length


def test_without_a_size_the_legacy_widths_stay(injector):
    # A launcher that predates --fault-size: 8 bytes at a named target.
    r = injector("inject", "0x100", 1 << 50, 0)
    assert r["accesses"] == [["r", 0x100, 8], ["w", 0x100, 8]]
    assert r["changed"] == [0x106]


@pytest.mark.parametrize("target,size,highest", [
    ("0x100", 0, 7),     # legacy: a named target with no size draws in one byte
    ("", 0, 7),          # legacy fallback: one byte
    ("0x100", 1, 7), ("0x100", 2, 15), ("0x100", 4, 31), ("0x100", 8, 63),
    ("0x100", 16, 7),    # invalid size: init() refuses it; the draw never shifts past 63
])
def test_the_fallback_mask_draw_keeps_the_legacy_domain(injector, target, size, highest):
    assert int(injector("draw", target, 0, size)) == 1 << highest


@pytest.mark.parametrize("size,mask,ok", [
    (1, 1 << 7, True), (1, 1 << 8, False), (4, 1 << 31, True), (4, 1 << 32, False),
    (8, 1 << 63, True), (0, 1 << 63, True), (3, 1, False), (16, 1, False),
])
def test_init_refuses_an_invalid_size_or_a_mask_outside_it(injector, size, mask, ok):
    assert injector("check", "0x100", mask, size) == ("ok" if ok else "fatal")
