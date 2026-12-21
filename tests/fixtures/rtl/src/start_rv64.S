/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* The startup of the c906-baremetal-rtl template: QEMU virt map, C906 I-cache on */
.section .text.start
.global _start
_start:
    /* Enable FPU: set mstatus.FS = 11 (Dirty) */
    li t0, (3 << 13)
    csrs mstatus, t0

    /* C906 I-cache, return stack, branch predictor and BTB on (MHCR
       0x7C1 = IE|RS|BPE|BTB): 2.6 times fewer cycles than with the caches
       off. The D-cache stays off, so the result the testbench reads from
       its memory is the one the core wrote. QEMU's c906fdv takes the
       write and models no cache, so the same ELF runs on both. */
    li t0, 0x71
    csrs 0x7c1, t0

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
