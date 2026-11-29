/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Three-hart witness: the four-hart witness (mh4witness) with its barriers
 * for 3 harts. All harts
 * start at _start and branch on mhartid; hart h keeps its marker (markers[h])
 * in s1 from its first instructions until it stores it. A token orders the
 * shared points whatever the schedule:
 *   harts 1-2: load the marker, add 1 to `arrived`, wait for `go`, then wait
 *              for token == h, pass probe_b, call common, store their slots,
 *              set token = h + 1, park
 *   hart 0:    calls fim_init (the window), waits for arrived == 2, passes
 *              probe_a, sets go and token = 1, waits for token == 3, calls
 *              common, stores its slots, fim_exit
 * So in the window probe_b runs on harts 1, 2 (K 0, 1) and common on harts
 * 1, 2, 0 (K 0, 1, 2). Slots of hart 3 (obs[3], [7], [11], [15]) stay 0.
 * obs[h] hart h's s1   obs[4+h] its first wait (hart 0: arrived, others: go)
 * obs[8+h] its token wait   obs[12+h] its mhartid
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    csrr  s0, mhartid
    la    t3, obs
    la    t4, flags
    bnez  s0, other

hart0:
    la    sp, __stack_top
    li    s1, 0x5a50                /* hart 0's marker */
    li    s3, 0
    li    s4, 0
    jal   ra, fim_init
    li    t1, 2
1:  addi  s3, s3, 1                 /* wait for the two arrivals */
    lw    t0, 0(t4)
    bne   t0, t1, 1b
    .global probe_a
probe_a:
    li    t0, 1
    sw    t0, 4(t4)                 /* go */
    sw    t0, 8(t4)                 /* token = 1 */
    li    t1, 3
2:  addi  s4, s4, 1                 /* wait for token == 3 */
    lw    t0, 8(t4)
    bne   t0, t1, 2b
    jal   ra, common
    sd    s1, 0(t3)
    sd    s3, 32(t3)
    sd    s4, 64(t3)
    sd    s0, 96(t3)
    jal   ra, fim_exit

other:
    la    sp, __stack_top
    slli  t0, s0, 12
    sub   sp, sp, t0
    la    t0, markers
    slli  t1, s0, 3
    add   t0, t0, t1
    ld    s1, 0(t0)                 /* hart h's marker */
    li    s3, 0
    li    s4, 0
    li    t0, 1
    amoadd.w zero, t0, (t4)         /* arrived += 1 */
3:  addi  s3, s3, 1                 /* wait for go */
    lw    t0, 4(t4)
    beqz  t0, 3b
4:  addi  s4, s4, 1                 /* wait for token == h */
    lw    t0, 8(t4)
    bne   t0, s0, 4b
    .global probe_b
probe_b:
    jal   ra, common
    slli  t1, s0, 3
    add   t2, t3, t1
    sd    s1, 0(t2)
    sd    s3, 32(t2)
    sd    s4, 64(t2)
    sd    s0, 96(t2)
    addi  t0, s0, 1
    sw    t0, 8(t4)                 /* token = h + 1 */
5:  j     5b                        /* parked */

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
6:  j     6b
    .size fim_exit, . - fim_exit

    .section .rodata
    .align 3
markers:
    .dword 0x5a50, 0xc3c1, 0x9692, 0x3c33

    .section .bss
    .align 3
    .global obs
    .type obs, @object
obs:
    .space 128
    .size obs, 128
    .global flags
    .type flags, @object
flags:
    .space 16
    .size flags, 16
