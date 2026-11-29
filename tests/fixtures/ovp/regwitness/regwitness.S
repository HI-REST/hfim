/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Extended register witness.
 * N = one-based instruction from reset; a fault at N lands before
 * instruction N executes. The numbering is fixed by regwitness.lst.
 *
 *   start     li t0, 3<<13 ; csrs mstatus, t0: mstatus.FS = Dirty, as the
 *             template's startup/riscv64/start.S does (the model resets
 *             with FS off; an fld then traps, RISCV_UFP)
 *   fp part   fld fa0 <- one (1.0, raw 0x3ff0000000000000), then
 *             fmv.x.d t1, fa0 (the FP consumer) and sd t1 -> fpres
 *   pc part   li t5, 0 ; skip: addi t5, t5, 1 (8-byte aligned) ;
 *             sd t5 -> pcres. A pc flip of bit 2 at `skip` jumps over
 *             the addi; at `skip+4` it re-executes it.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    li    t0, (3 << 13)
    csrs  mstatus, t0
    la    sp, stack_top
    jal   ra, fim_init
    la    t2, one
    fld   fa0, 0(t2)
    .global fpcons
fpcons:
    fmv.x.d t1, fa0
    la    t3, fpres
    sd    t1, 0(t3)
    la    t4, pcres
    li    t5, 0
    .balign 8
    .global skip
skip:
    addi  t5, t5, 1
    .global after
after:
    sd    t5, 0(t4)
    li    a0, 0
    jal   ra, fim_exit
1:  j     1b
    /* Never reached by the program: the all-zero word, an illegal
       instruction, as the landing place of the p4 pc fault (a trap the
       guest takes inside RAM, mcause 2 at mepc = illegal). */
    .global illegal
illegal:
    .word 0x00000000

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
    .global one
    .type one, @object
one:
    .dword 0x3ff0000000000000
    .size one, 8

    .bss
    .align 3
    .global fpres
    .type fpres, @object
fpres:
    .dword 0
    .size fpres, 8
    .global pcres
    .type pcres, @object
pcres:
    .dword 0
    .size pcres, 8
    .align 4
    .space 1024
stack_top:
