/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * The negative witness of the shared stack reservation check (offline only):
 * slwitness's program with the same single [__stack_bottom, __stack_top)
 * interval, whose startup instead carves private sub-stacks inside it:
 * hart 0's sp at __stack_top - 16, hart 1's at __stack_top - 0x2000. Every sp
 * lies inside the one interval, so geometry alone cannot tell this from a
 * shared reservation. Built twice: spwitness.elf, and spwitness_pairs.elf
 * (-DSECOND_PAIR) with a second recognised stack pair (_stack_bottom,
 * _stack_top) that disagrees with the region.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    csrr  s0, mhartid
    la    t3, obs
    la    t4, flags
    la    t5, __stack_top
    bnez  s0, hart1

hart0:
    addi  a5, t5, -96               /* the sentinel words' base */
    li    a4, 0
    li    a7, 12
    lui   s1, 0x5e170
1:  slli  t1, a4, 3
    add   t2, a5, t1
    add   t6, s1, a4                /* sentinel i = 0x5e170000 + i */
    sd    t6, 0(t2)
    addi  a4, a4, 1
    bne   a4, a7, 1b
    addi  sp, t5, -16               /* hart 0's sp: its own sub-stack below the top */
    fence rw, w                     /* release: the sentinels before arrive0 */
    li    t0, 1
    sw    t0, 0(t4)                 /* arrive0 */
2:  lw    t0, 4(t4)                 /* wait for arrive1 */
    beqz  t0, 2b
    jal   ra, fim_init
    .global probe_h0
probe_h0:
    addi  a6, sp, 0                 /* the probe: hart 0 only, once */
    li    t0, 1
    sw    t0, 8(t4)                 /* turn */
3:  lw    t0, 12(t4)                /* wait for done */
    beqz  t0, 3b
    fence r, rw                     /* acquire: obs[13] and the words after done */
    li    a4, 0
4:  slli  t1, a4, 3
    add   t2, a5, t1
    ld    t6, 0(t2)                 /* the later read */
    add   t2, t3, t1
    sd    t6, 0(t2)                 /* obs[i] */
    addi  a4, a4, 1
    bne   a4, a7, 4b
    sd    sp, 96(t3)                /* obs[12] = hart 0's sp */
    jal   ra, fim_exit

hart1:
    li    t6, 0x2000
    sub   sp, t5, t6                /* hart 1's sp: a private sub-stack 8 KiB lower */
    li    t0, 1
    sw    t0, 4(t4)                 /* arrive1 */
5:  lw    t0, 0(t4)                 /* wait for arrive0 */
    beqz  t0, 5b
6:  lw    t0, 8(t4)                 /* wait for turn */
    beqz  t0, 6b
    .global probe_h1
probe_h1:
    addi  a6, sp, 0                 /* the probe: hart 1 only, once */
    sd    sp, 104(t3)               /* obs[13] = hart 1's sp */
    fence rw, w                     /* release: obs[13] before done */
    li    t0, 1
    sw    t0, 12(t4)                /* done */
7:  j     7b                        /* parked */

    .global fim_init
    .type fim_init, @function
fim_init:
    ret
    .size fim_init, . - fim_init

    .global fim_exit
    .type fim_exit, @function
fim_exit:
    lui   s2, 0x100
    lui   s3, 0x5
    addiw s3, s3, 1365
    sw    s3, 0(s2)                 /* the virt test device: pass */
8:  j     8b
    .size fim_exit, . - fim_exit

    .section .data
    .balign 8
    .global obs
    .type obs, @object
obs:    .zero 112
    .size obs, 112
#ifdef SECOND_PAIR
    .global _stack_bottom
_stack_bottom: .zero 8
    .global _stack_top
_stack_top: .zero 8
#endif
    .global flags
    .type flags, @object
flags:  .zero 16
    .size flags, 16
