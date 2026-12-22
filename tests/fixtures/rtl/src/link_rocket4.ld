/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
 * SPDX-License-Identifier: MIT */
OUTPUT_ARCH(riscv)
ENTRY(_start)
SECTIONS
{
    . = 0x81200000;
    .text : { *(.text*) }
    . = ALIGN(8);
    .data : { *(.data*) }
}
