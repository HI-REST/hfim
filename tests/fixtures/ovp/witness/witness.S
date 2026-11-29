/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Timing witness for the OVP replay coordinate.
 *
 * Every instruction from reset is listed with its one-based number N, the
 * coordinate a faultlist row names. A fault at N lands before instruction
 * N executes (N-1 retired).
 *
 *   N=1  auipc sp        (la sp, stack_top)
 *   N=2  addi  sp
 *   N=3  jal   fim_init  -> fim_init reached with 3 retired
 *   N=4  ret             (fim_init)
 *   N=5  li    t0, 5     PRODUCER of t0
 *   N=6  add   t1, t0, t0  CONSUMER of t0
 *   N=7  auipc t2        (la t2, result)
 *   N=8  addi  t2
 *   N=9  sd    t1, 0(t2) result = t1
 *   N=10 li    a0, 0
 *   N=11 jal   fim_exit
 *
 * Flip t0 (x5) bit 0:
 *   coord 5 -> the producer overwrites it        -> result 10 (masked)
 *   coord 6 -> the consumer reads 4               -> result  8 (sdc)
 *   coord 7 -> t0 is dead after the consumer      -> result 10 (masked)
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, stack_top
    jal   ra, fim_init
    li    t0, 5
    add   t1, t0, t0
    la    t2, result
    sd    t1, 0(t2)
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
    li    t3, 0x100000          /* the virt test device */
    li    t4, 0x5555
    sw    t4, 0(t3)
2:  j     2b
    .size fim_exit, . - fim_exit

    .bss
    .align 3
    .global result
    .type result, @object
result:
    .dword 0
    .size result, 8
    .align 4
    .space 1024
stack_top:
