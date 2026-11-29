#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""Test golden flow with register dump to reproduce hang."""
import sys, time, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fim.core.qemu_controller import QEMUController
from fim.core.gdb_controller import GDBController

from fim.utils.elf_parser import detect_elf_arch

ELF = "build/quicksort_dmr/bin/quicksort_dmr.elf"
profile = detect_elf_arch(ELF)
if "error" in profile:
    raise SystemExit(profile["error"])
QEMU = profile["qemu_path"]
GDB = profile["gdb_path"]
PLUGIN = os.path.abspath("fim/plugins/libicount_breakpoint.so")

print("Creating QEMU controller WITH plugin...")
qemu = QEMUController(
    qemu_binary=QEMU, elf_path=ELF, machine="virt", cpu="c906fdv",
    memory="256M", gdb_port=1234, qmp_port=4444,
    snapshot_file="golden/quicksort_dmr/snapshot.qcow2",
    plugin_path=PLUGIN,
    plugin_args="output=/tmp/test_icount_reg.json,fim_init_addr=0x80000608",
)
qemu.start()
print(f"QEMU started, PID={qemu._process.pid}")

gdb = GDBController(gdb_binary=GDB, port=1234, timeout=30)
gdb.connect(elf_path=ELF)
gdb.set_qemu_controller(qemu)
print("GDB connected")

# Set breakpoints (same order as golden run)
gdb.set_breakpoint("main")
print("Set breakpoint at main")

# Capture initial trace (like golden run does)
print("Capturing initial trace entry...")
pc = gdb.get_pc()
print(f"  Initial PC = 0x{pc:x}")
for reg in ["ra", "sp", "a0", "a1", "a2", "a3", "t0", "t1"]:
    try:
        val = gdb.read_register(reg)
        print(f"  {reg} = 0x{val:x}")
    except Exception:
        pass

# Capture full register dump (like golden run does)
print("Capturing full register dump...")
for i in range(32):
    reg_name = f"x{i}"
    try:
        val = gdb.read_register(reg_name)
    except Exception:
        pass
print("  Done")

# Set state capture breakpoint (like golden run does AFTER register dump)
gdb.set_breakpoint("*0x800002e2")
print("Set state capture breakpoint at *0x800002e2")

# Continue to main
print("\nContinuing to main...")
result = gdb.continue_execution(timeout=30)
print(f"Stop reason: {result}")
pc = gdb.get_pc()
print(f"PC = 0x{pc:x}")

# Capture trace entry at breakpoint (like golden run does)
print("Capturing trace at breakpoint...")
for reg in ["ra", "sp", "a0", "a1", "a2", "a3", "t0", "t1"]:
    try:
        val = gdb.read_register(reg)
    except Exception:
        pass
print("  Done")

# savevm
print("\nDoing savevm via QMP...")
qemu.savevm("test_main")
print("savevm done")

# Continue (this might hang!)
print("\nContinuing after savevm...")
start = time.time()
try:
    result = gdb.continue_execution(timeout=20, uart_patterns=["VERIFICATION PASSED", "MISMATCH"])
    elapsed = time.time() - start
    print(f"Result after {elapsed:.1f}s: {result}")
except Exception as e:
    elapsed = time.time() - start
    print(f"FAILED after {elapsed:.1f}s: {e}")

exited, code = qemu.get_exit_status()
print(f"QEMU exit: exited={exited}, code={code}")

print("\nCleanup...")
try:
    gdb.disconnect()
except Exception:
    pass
try:
    qemu.stop()
except Exception:
    pass
print("Done")
