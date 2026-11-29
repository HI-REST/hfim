/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* Minimal RISC-V startup for QEMU virt bare-metal */
.section .text.start
.global _start
_start:
    la sp, __stack_top
    call main
1:  wfi
    j 1b
