#!/bin/sh
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# The build command of the loopback template: one bare-metal ELF per
# benchmark, for the QEMU virt machine, with the riscv64 cross compiler of
# the Server Image. hfim calls it as `tools/build.sh <benchmark dir>` from
# the repository root.
#
# A benchmark with a prj.conf is a Zephyr application, built the way the
# PolarFire template builds one: natively with ZEPHYR_BASE, else inside the
# template's Build Image with docker. A Server has neither, and the build
# says so.
set -eu
bench_dir="$1"
name=$(basename "$bench_dir")
if [ -f "$bench_dir/prj.conf" ]; then
    if [ -z "${ZEPHYR_BASE:-}" ] && ! command -v docker >/dev/null 2>&1; then
        echo "tools/build.sh: $name is a Zephyr application: set ZEPHYR_BASE," \
             "ZEPHYR_PYTHON and XPACK_CC_DIR for a native build, or install docker" \
             "for the Build Image; this machine has neither" >&2
        exit 1
    fi
    echo "tools/build.sh: the Zephyr build is not part of this test template" >&2
    exit 1
fi
cc="${RISCV_CC:-riscv64-unknown-elf-gcc}"
command -v "$cc" >/dev/null 2>&1 || {
    echo "tools/build.sh: no RISC-V compiler ($cc) on this machine" >&2; exit 1; }
# The same sources give the same ELF in any directory (a Run Tree on a
# Server has another path than the repository on a laptop): file names in
# the debug information are relative, and every object has a fixed name.
flags="-O1 -g -march=rv64imafdc -mabi=lp64d -mcmodel=medany -nostdlib -static
       -ffreestanding -Isdk/include -ffile-prefix-map=$(pwd)=.
       -Wa,--debug-prefix-map=$(pwd)=."
obj="build/$name/obj"
mkdir -p "$obj"
objects=""
for src in startup/riscv64/start.S "$bench_dir"/*.c sdk/src/fim_instrumentation.c \
           sdk/src/c_string.c; do
    o="$obj/$(basename "$src").o"
    # shellcheck disable=SC2086
    "$cc" $flags -c "$src" -o "$o"
    objects="$objects $o"
done
# shellcheck disable=SC2086
"$cc" $flags -Wl,--no-warn-rwx-segments -T startup/riscv64/link.ld $objects \
    -o "build/$name/$name.elf"
echo "built build/$name/$name.elf"
