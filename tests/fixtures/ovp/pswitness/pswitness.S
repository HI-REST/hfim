/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Persistence witness. After the
 * fault's instant the program writes the target with the value its stuck
 * bit contradicts, then reads it; a transient fault is overwritten, a
 * permanent one is applied again. Every instruction's address and
 * one-based number N from reset are in pswitness.lst.
 *
 *   t0 (x5)    li t0,1; [fault]; li t0,2; read; li t0,4; read; li t0,7; read
 *              stuck_at_1 bit 0: transient 2, 4, 7 - permanent 3, 5, 7
 *              (li t0,7 already has bit 0: a KEEP, no write)
 *   wmem       [fault]; sd -1; ld
 *              stuck_at_0 bit 3: transient ~0 - permanent ~0 ^ 8
 *   fa0 (f10)  fld 1.0; [fault]; fld 2.0; fmv.x.d
 *              stuck_at_0 bit 62: transient 0x4000000000000000 - permanent 0
 *   res[5]     the five reads, in order
 * FS is enabled first, as the template's startup does (the model resets
 * with FS off).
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
    li    t0, 1
    .global reg_fault
reg_fault:
    li    t0, 2
    mv    t1, t0
    li    t0, 4
    mv    t2, t0
    .global reg_keep
reg_keep:
    li    t0, 7
    mv    t4, t0
    la    t3, res
    sd    t1, 0(t3)
    sd    t2, 8(t3)
    sd    t4, 16(t3)
    la    t5, wmem
    li    t6, -1
    .global mem_fault
mem_fault:
    sd    t6, 0(t5)
    ld    a1, 0(t5)
    sd    a1, 24(t3)
    la    t2, fvals
    fld   fa0, 0(t2)
    .global fp_fault
fp_fault:
    fld   fa0, 8(t2)
    fmv.x.d a2, fa0
    sd    a2, 32(t3)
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
    .global wmem
    .type wmem, @object
wmem:
    .dword 0
    .size wmem, 8
    .global res
    .type res, @object
res:
    .dword 0, 0, 0, 0, 0
    .size res, 40

    .data
    .align 3
    .global fvals
    .type fvals, @object
fvals:
    .dword 0x3ff0000000000000, 0x4000000000000000
    .size fvals, 16
