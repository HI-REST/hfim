/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * CSR role witness. Each fault point is
 * a label (breakpoint mode, hit 0); the program's observable effect of the
 * CSR's role goes to obs[0..4]:
 *   obs[0] mscratch read after ms_read          (golden 0x5a5)
 *   obs[1] fadd.d 1.0 + 1.0 at fs_point, FS = Initial   (golden 2.0 raw)
 *   obs[2] fdiv.d 1.0 / 10.0 at fr_point, dynamic rm    (golden RNE)
 *   obs[3] marker of the trap handler the ecall at tv_point reaches (1 or 2)
 *   obs[4] 5, set by the instruction after the ecall (mret's return target)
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
    li    t0, 0x5a5
    csrw  mscratch, t0
    .global ms_read
ms_read:
    csrr  t1, mscratch
    sd    t1, 0(t3)
    la    t2, fvals
    fld   fa0, 0(t2)                /* an FP write sets FS to Dirty ... */
    li    t0, (1 << 14)
    csrc  mstatus, t0               /* ... so FS = 01 (Initial) is set after it */
    .global fs_point
fs_point:
    fadd.d fa1, fa0, fa0
    fmv.x.d t1, fa1
    sd    t1, 8(t3)
    li    t0, (3 << 13)
    csrs  mstatus, t0               /* FS = 11 again */
    fld   fa2, 8(t2)
    .global fr_point
fr_point:
    fdiv.d fa3, fa0, fa2            /* rm = dyn: frm (0, RNE) */
    fmv.x.d t1, fa3
    sd    t1, 16(t3)
    la    t0, handler_a
    csrw  mtvec, t0
    li    t5, 0
    .global tv_point
tv_point:
    ecall
    .global after_ecall
after_ecall:
    li    t5, 5
    sd    t5, 32(t3)
    li    a0, 0
    jal   ra, fim_exit
1:  j     1b

    .balign 256
    .global handler_a
handler_a:
    li    t6, 1
    sd    t6, 24(t3)
    csrr  t4, mepc
    addi  t4, t4, 4
    csrw  mepc, t4
    .global ep_point
ep_point:
    mret

    .balign 64
    .global handler_b
handler_b:
    li    t6, 2
    sd    t6, 24(t3)
    csrr  t4, mepc
    addi  t4, t4, 4
    csrw  mepc, t4
    mret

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

    .data
    .align 3
    .global fvals
fvals:
    .dword 0x3ff0000000000000, 0x4024000000000000   /* 1.0, 10.0 */

    .bss
    .align 3
    .global obs
    .type obs, @object
obs:
    .dword 0, 0, 0, 0, 0
    .size obs, 40
