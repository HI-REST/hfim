/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Two-hart witness. Both harts
 * start at _start and branch on mhartid. Each keeps a distinct marker in
 * s1 (hart 0: 0x5a50, hart 1: 0xc3c1) from its first instructions until it
 * stores it; the barriers order the labelled points whatever the schedule:
 *   hart 1 sets s1, then `arrived`; waits for `go`
 *   hart 0 calls fim_init (the window), waits for `arrived`,
 *          probe_a (only hart 0), sets `go`, waits for `done`
 *   hart 1 probe_b (only hart 1), calls common (its 1st execution in the
 *          window), stores its slots, sets `done`, parks
 *   hart 0 calls common (2nd execution), stores its slots, fim_exit
 * obs[0] hart 0's s1   obs[1] hart 1's s1
 * obs[2] hart 0's waits for arrived   obs[3] hart 0's waits for done
 * obs[4] hart 1's waits for go        (the schedule, measured)
 * obs[5] hart 0's mhartid   obs[6] hart 1's mhartid
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    csrr  s0, mhartid
    la    t3, obs
    la    t4, flags
    bnez  s0, hart1

hart0:
    la    sp, __stack_top
    li    s1, 0x5a50                /* hart 0's marker */
    li    s3, 0
    li    s4, 0
    jal   ra, fim_init
1:  addi  s3, s3, 1                 /* wait for hart 1's arrival */
    lw    t0, 0(t4)
    beqz  t0, 1b
    .global probe_a
probe_a:
    li    t0, 1
    sw    t0, 4(t4)                 /* go */
2:  addi  s4, s4, 1                 /* wait for hart 1's done */
    lw    t0, 8(t4)
    beqz  t0, 2b
    jal   ra, common
    sd    s1, 0(t3)
    sd    s3, 16(t3)
    sd    s4, 24(t3)
    sd    s0, 40(t3)
    jal   ra, fim_exit

hart1:
    la    sp, __stack_top
    li    t0, 0x1000
    sub   sp, sp, t0
    li    s1, 0xc3c1                /* hart 1's marker */
    li    s3, 0
    li    t0, 1
    sw    t0, 0(t4)                 /* arrived */
3:  addi  s3, s3, 1                 /* wait for go */
    lw    t0, 4(t4)
    beqz  t0, 3b
    .global probe_b
probe_b:
    jal   ra, common
    sd    s1, 8(t3)
    sd    s3, 32(t3)
    sd    s0, 48(t3)
    li    t0, 1
    sw    t0, 8(t4)                 /* done */
4:  j     4b                        /* parked */

    .global common
    .type common, @function
common:
    addi  s6, s6, 1
    ret
    .size common, . - common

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
5:  j     5b
    .size fim_exit, . - fim_exit

    .section .bss
    .align 3
    .global obs
    .type obs, @object
obs:
    .space 56
    .size obs, 56
    .global flags
    .type flags, @object
flags:
    .space 16
    .size flags, 16
