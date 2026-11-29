/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * stepi witness: one hart, the ELF entry
 * at 0x80000000. Six instructions at the entry, each writing a distinct
 * register with a distinct value, so the instant a stop lands at is visible
 * both as its pc and as which registers are already written:
 *   I1 0x80000000 li a0, 0x11      I4 0x8000000c li a3, 0x44
 *   I2 0x80000004 li a1, 0x22      I5 0x80000010 li a4, 0x55
 *   I3 0x80000008 li a2, 0x33      I6 0x80000014 li a5, 0x66
 * then obs[0..5] = a0..a5, obs[6] = s1, obs[7] = s2 (never written by the
 * program), a0 = 0 (fim_exit's argument, the exit code HFIM reads at the
 * stop; with a0 = 0x11 the run would exit 17), fim_init,
 * fim_exit. A flip of the register an instruction is
 * about to write is masked (the write replaces it); a flip of a register
 * already written, or of s1/s2, reaches obs.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    li    a0, 0x11
    li    a1, 0x22
    li    a2, 0x33
    li    a3, 0x44
    li    a4, 0x55
    li    a5, 0x66
    .global after_seq
after_seq:
    la    t3, obs
    sd    a0, 0(t3)
    sd    a1, 8(t3)
    sd    a2, 16(t3)
    sd    a3, 24(t3)
    sd    a4, 32(t3)
    sd    a5, 40(t3)
    sd    s1, 48(t3)
    sd    s2, 56(t3)
    li    a0, 0                     /* fim_exit(0): the exit code HFIM reads */
    jal   ra, fim_init
    .global after_init
after_init:
    jal   ra, fim_exit

    .global fim_init
    .type fim_init, @function
fim_init:
    ret
    .size fim_init, . - fim_init

    .global fim_exit
    .type fim_exit, @function
fim_exit:
    lui   t1, 0x100
    lui   t2, 0x5
    addiw t2, t2, 1365
    sw    t2, 0(t1)                 /* the virt test device: pass */
1:  j     1b
    .size fim_exit, . - fim_exit

    .section .data
    .balign 8
    .global obs
    .type obs, @object
obs:    .zero 64
    .size obs, 64
