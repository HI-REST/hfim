/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* The startup of the c906-baremetal-rtl template: QEMU virt map, C906 I-cache
   and D-cache on (start_rv64.S with MHCR 0x7F, for sum_dcache_riscv64.elf) */
.section .text.start
.global _start
_start:
    /* Enable FPU: set mstatus.FS = 11 (Dirty) */
    li t0, (3 << 13)
    csrs mstatus, t0

    /* C906 caches on as the boot firmware of real C906 parts sets them
       (MHCR 0x7C1 = 0x7F: IE|DE|WA|WB|RS|BPE|BTB): the D-cache on,
       write-back and write-allocate, so the result is in a dirty line at
       the end; hfim-sim-rtl 0.8.0 reads it through the D-cache. */
    li t0, 0x7f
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
