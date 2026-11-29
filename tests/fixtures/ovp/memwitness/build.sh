#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# Rebuild memwitness.elf (checked in, so offline tests need no toolchain).
# Linked with the virt map's RAM-only script, as the register witness.
set -euo pipefail
cd "$(dirname "$0")"
riscv64-unknown-elf-gcc -march=rv64gc -mabi=lp64d -nostdlib -nostartfiles -static \
    -Wl,-T,../witness/link.ld -Wl,--build-id=none -Wl,--no-warn-rwx-segments \
    -o memwitness.elf memwitness.S
riscv64-unknown-elf-objdump -d -j .text memwitness.elf > memwitness.lst
