/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * SMP parity witness: one program
 * for QEMU (virt, -bios none, -smp 2) and OVP, the same loaded image. Two
 * harts; fim_cpu_hart = [1, 0] (CPU 0 on hart 1, CPU 1 on hart 0); percpu
 * holds a 16-byte slot per CPU, CPU c's at percpu + 16 c. What a fault does
 * follows from the program's order, not the harts' interleaving:
 *   both harts fill their CPU's slot, then meet at a barrier (arrive0/1)
 *   hart 0 (CPU 1, slot 1): fim_init; init_done; four iterations of
 *     probe0 (a pc only hart 0 executes), each followed by a read of its
 *     slot's word 0 into obs[i]; then its word 1 into obs[8]; turn
 *   hart 1 (CPU 0, slot 0): waits for turn; four iterations of probe1 (only
 *     hart 1), each followed by a read of its slot's word 0 into obs[4 + i];
 *     its word 1 into obs[9]; done; parks
 *   hart 0 waits for done, stores its mhartid, fim_exit
 * A flip written at the K-th visit of a probe (the stop before it) is seen
 * by that iteration's read and every later one, not by the earlier ones; a
 * flip of a word no later read loads is masked. obs[10], obs[11]: mhartids.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    csrr  s0, mhartid
    la    t3, obs
    la    t4, flags
    la    t5, percpu
    bnez  s0, hart1

hart0:
    addi  a5, t5, 16                /* CPU 1's slot */
    lui   s1, 0x5a5a0
    sd    s1, 0(a5)
    addi  s2, s1, 1
    sd    s2, 8(a5)
    li    t0, 1
    sw    t0, 0(t4)                 /* arrive0 */
1:  lw    t0, 4(t4)                 /* wait for arrive1 */
    beqz  t0, 1b
    jal   ra, fim_init
    li    t0, 1
    sw    t0, 8(t4)                 /* init_done */
    li    a4, 0
    mv    a6, t3
    li    a7, 4
2:
    .global probe0
probe0:
    addi  a4, a4, 1                 /* the probe: hart 0 only */
    ld    a1, 0(a5)                 /* the read after it */
    sd    a1, 0(a6)
    addi  a6, a6, 8
    bne   a4, a7, 2b
    .global tail0
tail0:
    ld    a2, 8(a5)
    sd    a2, 64(t3)                /* obs[8] */
    li    t0, 1
    sw    t0, 12(t4)                /* turn */
3:  lw    t0, 16(t4)                /* wait for done */
    beqz  t0, 3b
    sd    s0, 80(t3)                /* obs[10] */
    jal   ra, fim_exit

hart1:
    mv    a5, t5                    /* CPU 0's slot */
    lui   s1, 0xc3c30
    sd    s1, 0(a5)
    addi  s2, s1, 1
    sd    s2, 8(a5)
    li    t0, 1
    sw    t0, 4(t4)                 /* arrive1 */
4:  lw    t0, 0(t4)                 /* wait for arrive0 */
    beqz  t0, 4b
5:  lw    t0, 12(t4)                /* wait for turn */
    beqz  t0, 5b
    li    a4, 0
    addi  a6, t3, 32
    li    a7, 4
6:
    .global probe1
probe1:
    addi  a4, a4, 1                 /* the probe: hart 1 only */
    ld    a1, 0(a5)
    sd    a1, 0(a6)
    addi  a6, a6, 8
    bne   a4, a7, 6b
    .global tail1
tail1:
    ld    a2, 8(a5)
    sd    a2, 72(t3)                /* obs[9] */
    sd    s0, 88(t3)                /* obs[11] */
    li    t0, 1
    sw    t0, 16(t4)                /* done */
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
obs:    .zero 96
    .size obs, 96
    .global percpu
    .type percpu, @object
percpu: .zero 32
    .size percpu, 32
    .global flags
    .type flags, @object
flags:  .zero 20
    .size flags, 20
    .balign 4
    .global fim_cpu_hart
    .type fim_cpu_hart, @object
fim_cpu_hart: .word 1, 0
    .size fim_cpu_hart, 8
