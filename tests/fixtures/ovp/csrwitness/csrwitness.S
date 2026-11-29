/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * CSR probe witness. Every probe row faults one
 * CSR at csr_reads (N=9, before the first read); the program then reads all
 * nine supported CSRs, in this order, into obs[0..8]:
 *   mscratch mepc mtvec mcause mtval mstatus fflags frm fcsr
 * so each row shows the program's own read of the faulted CSR and of the
 * FP aliases (fcsr = frm << 5 | fflags). The machine CSRs come first: a fault
 * that clears mstatus.FS makes the FP reads trap after the others are kept.
 * The golden's obs is the initial value of each CSR at the instant.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    li    t0, (3 << 13)
    csrs  mstatus, t0
    la    sp, __stack_top
    jal   ra, fim_init
    la    t3, obs
    .global csr_reads
csr_reads:
    csrr  t1, mscratch
    sd    t1, 0(t3)
    csrr  t1, mepc
    sd    t1, 8(t3)
    csrr  t1, mtvec
    sd    t1, 16(t3)
    csrr  t1, mcause
    sd    t1, 24(t3)
    csrr  t1, mtval
    sd    t1, 32(t3)
    csrr  t1, mstatus
    sd    t1, 40(t3)
    csrr  t1, fflags
    sd    t1, 48(t3)
    csrr  t1, frm
    sd    t1, 56(t3)
    csrr  t1, fcsr
    sd    t1, 64(t3)
    li    a0, 0
    jal   ra, fim_exit
1:  j     1b

    .text
    .global fim_init
    .type fim_init, @function
fim_init:
    ret
    .size fim_init, . - fim_init

    .global fim_exit
    .type fim_exit, @function
fim_exit:
    li    s2, 0x100000
    li    s3, 0x5555
    sw    s3, 0(s2)
2:  j     2b
    .size fim_exit, . - fim_exit

    .bss
    .align 3
    .global obs
    .type obs, @object
obs:
    .dword 0, 0, 0, 0, 0, 0, 0, 0, 0
    .size obs, 72
