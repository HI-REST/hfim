#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild sum_riscv32.elf and sum_dmr_riscv32.elf (checked in, so the tests
# need no toolchain) from src/ and an hfim-sdk checkout (HFIM_SDK_SRC, else
# the sibling of this repository), as hfim-sdk 1.6 builds --arch riscv32.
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
