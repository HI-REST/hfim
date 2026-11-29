#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild ivwitness.elf (checked in, so offline tests need no toolchain).
set -euo pipefail
cd "$(dirname "$0")"
riscv64-unknown-elf-gcc -march=rv64gc -mabi=lp64d -nostdlib -nostartfiles -static \
    -Wl,-T,../witness/link.ld -Wl,--build-id=none -Wl,--no-warn-rwx-segments \
    -o ivwitness.elf ivwitness.S
riscv64-unknown-elf-objdump -d -j .text ivwitness.elf > ivwitness.lst
