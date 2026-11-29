/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Inverted-stack witness. At inv_point
 * the live stack window is [sp, __stack_top), four 8-byte words
 * (a 32-byte frame), zero at load. After it the program stores every byte of
 * the four words, one at a time (byte j of word w = 0x10 + 8w + j), reads
 * each word into obs[w], then stores the 8-byte constant 0x0123456789abcdef
 * into each word and reads it into obs[4 + w]. Whatever word and byte a
 * .stack-live draw picks, the program writes the affected byte once alone,
 * the other bytes of its word apart, and the whole word once.
 * Every instruction's address and number from reset are in lswitness.lst.
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, __stack_top
    jal   ra, fim_init
    la    t3, obs
    addi  sp, sp, -32
    .global inv_point
inv_point:
    li    t0, 0x10
    sb    t0, 0(sp)
    li    t0, 0x11
    sb    t0, 1(sp)
    li    t0, 0x12
    sb    t0, 2(sp)
    li    t0, 0x13
    sb    t0, 3(sp)
    li    t0, 0x14
    sb    t0, 4(sp)
    li    t0, 0x15
    sb    t0, 5(sp)
    li    t0, 0x16
    sb    t0, 6(sp)
    li    t0, 0x17
    sb    t0, 7(sp)
    li    t0, 0x18
    sb    t0, 8(sp)
    li    t0, 0x19
    sb    t0, 9(sp)
    li    t0, 0x1a
    sb    t0, 10(sp)
    li    t0, 0x1b
    sb    t0, 11(sp)
    li    t0, 0x1c
    sb    t0, 12(sp)
    li    t0, 0x1d
    sb    t0, 13(sp)
    li    t0, 0x1e
    sb    t0, 14(sp)
    li    t0, 0x1f
    sb    t0, 15(sp)
    li    t0, 0x20
    sb    t0, 16(sp)
    li    t0, 0x21
    sb    t0, 17(sp)
    li    t0, 0x22
    sb    t0, 18(sp)
    li    t0, 0x23
    sb    t0, 19(sp)
    li    t0, 0x24
    sb    t0, 20(sp)
    li    t0, 0x25
    sb    t0, 21(sp)
    li    t0, 0x26
    sb    t0, 22(sp)
    li    t0, 0x27
    sb    t0, 23(sp)
    li    t0, 0x28
    sb    t0, 24(sp)
    li    t0, 0x29
    sb    t0, 25(sp)
    li    t0, 0x2a
    sb    t0, 26(sp)
    li    t0, 0x2b
    sb    t0, 27(sp)
    li    t0, 0x2c
    sb    t0, 28(sp)
    li    t0, 0x2d
    sb    t0, 29(sp)
    li    t0, 0x2e
    sb    t0, 30(sp)
    li    t0, 0x2f
    sb    t0, 31(sp)
    ld    t1, 0(sp)
    sd    t1, 0(t3)
    ld    t1, 8(sp)
    sd    t1, 8(t3)
    ld    t1, 16(sp)
    sd    t1, 16(t3)
    ld    t1, 24(sp)
    sd    t1, 24(t3)
    li    t2, 0x0123456789abcdef
    sd    t2, 0(sp)
    sd    t2, 8(sp)
    sd    t2, 16(sp)
    sd    t2, 24(sp)
    ld    t1, 0(sp)
    sd    t1, 32(t3)
    ld    t1, 8(sp)
    sd    t1, 40(t3)
    ld    t1, 16(sp)
    sd    t1, 48(t3)
    ld    t1, 24(sp)
    sd    t1, 56(t3)
    addi  sp, sp, 32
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
    li    t4, 0x100000          /* the virt test device */
    li    t5, 0x5555
    sw    t5, 0(t4)
2:  j     2b
    .size fim_exit, . - fim_exit

    .bss
    .align 3
    .global obs
    .type obs, @object
obs:
    .space 64
    .size obs, 64
