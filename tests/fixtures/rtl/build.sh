#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild sum_riscv32.elf and sum_dmr_riscv32.elf (checked in, so the tests
# need no toolchain) from src/ and an hfim-sdk checkout (HFIM_SDK_SRC, else
# the sibling of this repository), as hfim-sdk 1.6 builds --arch riscv32;
# and sum_riscv64.elf, the same sum for the openC906 design, as hfim-sdk
# builds --arch riscv64, with the c906-baremetal-rtl template's startup;
# and sum_dcache_riscv64.elf, that sum with the D-cache on (MHCR 0x7F).
set -euo pipefail
cd "$(dirname "$0")"
sdk="${HFIM_SDK_SRC:-../../../../hfim-sdk}"
sdk="$(cd "$sdk" && pwd)"
flags=(-O1 -g -march=rv32i -mabi=ilp32 -mcmodel=medlow -nostdlib -static -ffreestanding
       -ffile-prefix-map="$PWD"=. -ffile-prefix-map="$sdk"=hfim-sdk -I"$sdk/include")
# One named object per source: gcc's temporary object names would otherwise
# land in the symbol table and make two builds differ.
obj=$(mktemp -d)
trap 'rm -rf "$obj"' EXIT
for b in sum sum_dmr; do
    riscv64-unknown-elf-gcc "${flags[@]}" -c src/start.S -o "$obj/start.o"
    riscv64-unknown-elf-gcc "${flags[@]}" -c "src/$b.c" -o "$obj/$b.o"
    riscv64-unknown-elf-gcc "${flags[@]}" -c "$sdk/src/fim_instrumentation.c" -o "$obj/fim_instrumentation.o"
    riscv64-unknown-elf-gcc "${flags[@]}" -c "$sdk/src/c_string.c" -o "$obj/c_string.o"
    (cd "$obj" && riscv64-unknown-elf-gcc "${flags[@]}" -Wl,--no-warn-rwx-segments -Wl,--build-id=none \
        -T "$OLDPWD/src/link.ld" start.o "$b.o" fim_instrumentation.o c_string.o \
        -o "$OLDPWD/${b}_riscv32.elf" -lgcc)
done
flags64=(-O1 -g -march=rv64imafdc -mabi=lp64d -mcmodel=medany -nostdlib -static -ffreestanding
         -ffile-prefix-map="$PWD"=. -ffile-prefix-map="$sdk"=hfim-sdk -I"$sdk/include")
for v in "" _dcache; do
    riscv64-unknown-elf-gcc "${flags64[@]}" -c "src/start_rv64$v.S" -o "$obj/start.o"
    riscv64-unknown-elf-gcc "${flags64[@]}" -c src/sum.c -o "$obj/sum.o"
    riscv64-unknown-elf-gcc "${flags64[@]}" -c "$sdk/src/fim_instrumentation.c" -o "$obj/fim_instrumentation.o"
    riscv64-unknown-elf-gcc "${flags64[@]}" -c "$sdk/src/c_string.c" -o "$obj/c_string.o"
    (cd "$obj" && riscv64-unknown-elf-gcc "${flags64[@]}" -Wl,--no-warn-rwx-segments -Wl,--build-id=none \
        -T "$OLDPWD/src/link_rv64.ld" start.o sum.o fim_instrumentation.o c_string.o \
        -o "$OLDPWD/sum${v}_riscv64.elf" -lgcc)
done
# rocket4_stub_riscv64.elf: the symbols a rocket4 campaign resolves, linked at
# 0x81200000 as zephyr_pi is (the unit tests answer for the testbench).
riscv64-unknown-elf-gcc -march=rv64imac -mabi=lp64 -c src/rocket4_stub.S -o "$obj/rocket4_stub.o"
(cd "$obj" && riscv64-unknown-elf-gcc -march=rv64imac -mabi=lp64 -nostdlib -static \
    -Wl,--build-id=none -Wl,--no-warn-rwx-segments -T "$OLDPWD/src/link_rocket4.ld" rocket4_stub.o \
    -o "$OLDPWD/rocket4_stub_riscv64.elf")
