/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Per-CPU memory witness. Two harts;
 * the program publishes its CPU-to-hart map fim_cpu_hart = [1, 0]
 * (CPU 0 runs on hart 1, CPU 1 on hart 0: not the identity) and a per-CPU
 * array percpu of two 16-byte slots, CPU c's at percpu + 16 c. Each hart
 * fills its CPU's slot with its marker before fim_init, runs a delay inside
 * the window, then reads the slot back into obs; a flip of a slot's bit
 * before that read is an SDC of that hart's observables, after it masked.
 *   hart 0 (CPU 1): slot 1, markers 0x5a5a0000 + i; fim_init; delay; reads
 *   hart 1 (CPU 0): slot 0, markers 0xc3c30000 + i; delay; reads; parks
 * obs[0], obs[1] hart 0's slot (CPU 1)   obs[2], obs[3] hart 1's slot (CPU 0)
 * obs[4] hart 0's mhartid                obs[5] hart 1's mhartid
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    csrr  s0, mhartid
    la    t3, obs
    la    t4, percpu
    bnez  s0, hart1

hart0:
    addi  t5, t4, 16                /* CPU 1's slot */
    lui   s1, 0x5a5a0
    sd    s1, 0(t5)
    addi  s2, s1, 1
    sd    s2, 8(t5)
    jal   ra, fim_init
    lui   t1, 12
    addiw t1, t1, 842               /* 49994 iterations */
1:  addi  t1, t1, -1
    bnez  t1, 1b
    .global read0
read0:
    ld    a1, 0(t5)
    ld    a2, 8(t5)
    sd    a1, 0(t3)
    sd    a2, 8(t3)
    sd    s0, 32(t3)
    jal   ra, fim_exit

hart1:
    mv    t5, t4                    /* CPU 0's slot */
    lui   s1, 0xc3c30
    sd    s1, 0(t5)
    addi  s2, s1, 1
    sd    s2, 8(t5)
    lui   t1, 24
    addiw t1, t1, 1684              /* 99988 iterations */
2:  addi  t1, t1, -1
    bnez  t1, 2b
    .global read1
read1:
    ld    a1, 0(t5)
    ld    a2, 8(t5)
    sd    a1, 16(t3)
    sd    a2, 24(t3)
    sd    s0, 40(t3)
3:  j     3b                        /* parked */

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
4:  j     4b
    .size fim_exit, . - fim_exit

    .section .data
    .balign 8
    .global obs
    .type obs, @object
obs:    .zero 48
    .size obs, 48
    .global percpu
    .type percpu, @object
percpu: .zero 32
    .size percpu, 32
    .global fim_cpu_hart
    .type fim_cpu_hart, @object
fim_cpu_hart: .word 1, 0
    .size fim_cpu_hart, 8
