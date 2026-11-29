/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * .stack-live multi-hart witness:
 * one program for QEMU (virt, -bios none, -smp 2) and OVP, the same loaded
 * image. One stack reservation shared by both harts, [__stack_bottom,
 * __stack_top) from the link script, with one declared top. Each hart sets
 * its own sp inside it, at a known distinct value:
 *   hart 0: sp = __stack_top - 32   (a 4-word live window)
 *   hart 1: sp = __stack_top - 96   (a 12-word live window)
 * Nothing pushes onto the stack (no call saves anything there). What a fault
 * does follows from the program's order, not the harts' interleaving:
 *   hart 0 writes 12 distinct sentinel words over [__stack_top - 96,
 *     __stack_top), then meets hart 1 at a barrier (arrive0/1)
 *   hart 0: fim_init; probe_h0 (a pc only hart 0 executes, once); turn
 *   hart 1: waits for turn; probe_h1 (only hart 1, once); done; parks
 *   hart 0 waits for done, copies the 12 words into obs[0..11], stores its
 *     sp into obs[12]; hart 1 stored its sp into obs[13] before done; fim_exit
 * Ordering (RVWMO): hart 0's sentinel stores are released before arrive0
 * (fence rw,w); hart 1's obs[13] store is released before done (fence
 * rw,w); hart 0 acquires after its wait for done (fence r,rw) before it reads
 * the words and obs. arrive1 and turn order control only (no data they
 * guard); the fault is written by the debugger with the harts stopped.
 * The 12 words are written only before the barrier and read only after both
 * probes: a flip at either probe of a word in [__stack_top - 96, __stack_top)
 * shows in exactly one obs[i], i = (address - (__stack_top - 96)) / 8.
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
    addi  sp, t5, -32               /* hart 0's sp */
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
    addi  sp, t5, -96               /* hart 1's sp */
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
    .global flags
    .type flags, @object
flags:  .zero 16
    .size flags, 16
