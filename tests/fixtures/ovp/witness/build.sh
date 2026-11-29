#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild witness.elf (checked in, so offline tests need no toolchain).
# Linked with link.ld (the virt map's RAM only): -Ttext alone put the ELF
# headers in a LOAD segment below the RAM base, which the OVP loader
# refuses (OR_SAI, unmapped region).
set -euo pipefail
cd "$(dirname "$0")"
riscv64-unknown-elf-gcc -march=rv64gc -mabi=lp64d -nostdlib -nostartfiles -static \
    -Wl,-T,link.ld -Wl,--build-id=none -Wl,--no-warn-rwx-segments -o witness.elf witness.S
riscv64-unknown-elf-objdump -d witness.elf > witness.lst
