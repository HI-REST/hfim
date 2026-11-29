/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* Minimal RISC-V startup for QEMU virt bare-metal */
.section .text.start
.global _start
_start:
    /* Enable FPU: set mstatus.FS = 11 (Dirty) */
    li t0, (3 << 13)
    csrs mstatus, t0

    /* Zero BSS */
    la t0, __bss_start
    la t1, __bss_end
1:  bgeu t0, t1, 2f
    sd zero, 0(t0)
    addi t0, t0, 8
    j 1b
2:

    la sp, __stack_top
    call main
3:  wfi
    j 3b
