#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild spwitness.elf and spwitness_pairs.elf (checked in, so offline tests need no toolchain).
set -euo pipefail
cd "$(dirname "$0")"
for v in "" _pairs; do
    def=""; [ -n "$v" ] && def="-DSECOND_PAIR"
    riscv64-unknown-elf-gcc -march=rv64gc -mabi=lp64d -nostdlib -nostartfiles -static $def \
        -Wl,-T,../witness/link.ld -Wl,--build-id=none -Wl,--no-warn-rwx-segments \
        -o "spwitness$v.elf" spwitness.S
done
riscv64-unknown-elf-objdump -d -j .text spwitness.elf > spwitness.lst
