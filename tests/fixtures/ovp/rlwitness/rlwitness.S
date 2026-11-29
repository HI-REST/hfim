/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Relay witness. Two harts; with 100000 instructions per hart per slice,
 * hart 1 first (the licensed model's schedule), hart 0 is calibrated so that `jal fim_init` is the last instruction
 * of its first slice and `jal fim_exit` the last of its third: fim_init and
 * fim_exit are the pcs hart 0 resumes on. The barriers order the rest:
 *   hart 1 sets s1, then waits for `go` (all of its first two slices)
 *   hart 0 delay, fim_init (on its resume), sets `go`, waits for `done`
 *   hart 1 sees `go`, calls common, stores its slots, sets `done`, parks
 *   hart 0 sees `done`, calls common, stores its slots, delay, fim_exit
 * obs[0] hart 0's s1   obs[1] hart 1's s1   obs[2] hart 0's waits for done
 * obs[3] hart 1's waits for go   obs[4] common's executions (s6, hart 0)
 * obs[5] hart 0's mhartid   obs[6] hart 1's mhartid
 */
/* 6 + 2 + 2 + 1 + 2 x 49994 instructions, then the jal: the 100000th */
#define DELAY1_HI 12
#define DELAY1_LO 842
/* hart 0 reaches the second delay at count 200009 (its wait for done ends
   in its third slice, by the schedule above): 200009 + 2 + 2 x 49994, then the
   jal: the 300000th, the last of that slice */
#define DELAY2_HI 12
#define DELAY2_LO 842
#define PAD2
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
    lui   s1, 0x6
    addiw s1, s1, -1456             /* hart 0's marker 0x5a50 */
    lui   t1, DELAY1_HI
    addiw t1, t1, DELAY1_LO
    nop
1:  addi  t1, t1, -1                /* the first delay */
    bnez  t1, 1b
    .global init_call
init_call:
    jal   ra, fim_init              /* hart 0's 100000th instruction */
    li    t0, 1
    sw    t0, 4(t4)                 /* go */
2:  addi  s4, s4, 1                 /* wait for hart 1's done */
    lw    t0, 8(t4)
    beqz  t0, 2b
    jal   ra, common
    sd    s1, 0(t3)
    sd    s4, 16(t3)
    sd    s6, 32(t3)
    sd    s0, 40(t3)
    lui   t1, DELAY2_HI
    addiw t1, t1, DELAY2_LO
    PAD2
3:  addi  t1, t1, -1                /* the second delay */
    bnez  t1, 3b
    .global exit_call
exit_call:
    jal   ra, fim_exit              /* hart 0's 300000th instruction */

hart1:
    lui   s1, 0xc
    addiw s1, s1, 961               /* hart 1's marker 0xc3c1 */
4:  addi  s3, s3, 1                 /* wait for go */
    lw    t0, 4(t4)
    beqz  t0, 4b
    jal   ra, common
    sd    s1, 8(t3)
    sd    s3, 24(t3)
    sd    s0, 48(t3)
    li    t0, 1
    sw    t0, 8(t4)                 /* done */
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
    lui   s2, 0x100
    lui   s3, 0x5
    addiw s3, s3, 1365
    sw    s3, 0(s2)                 /* the virt test device: pass */
6:  j     6b
    .size fim_exit, . - fim_exit

    .section .data
    .balign 8
    .global obs
obs:    .zero 56
    .global flags
flags:  .zero 16
