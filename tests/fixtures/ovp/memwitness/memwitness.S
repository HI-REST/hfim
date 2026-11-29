/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Memory witness for the OVP backend.
 * Every instruction from reset has its one-based number N; a fault at N
 * lands before instruction N executes (N-1 retired).
 *
 *   N=1-2  la sp, stack_top
 *   N=3    jal fim_init           (fim_init reached with 3 retired)
 *   N=4    ret                    (fim_init)
 *   N=5-6  la t2, src
 *   N=7    ld t0, 0(t2)           the only read of src
 *   N=8-9  la t3, result
 *   N=10   tgt: addi t0, t0, 1    .text target (imm at bits 31:20)
 *   N=11   sd t0, 0(t3)           result = src + 1
 *   N=12   li a0, 0
 *   N=13   jal fim_exit           (fim_exit reached with 13 retired)
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, stack_top
    jal   ra, fim_init
    la    t2, src
    ld    t0, 0(t2)
    la    t3, result
    .global tgt
tgt:
    addi  t0, t0, 1
    sd    t0, 0(t3)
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

    .data
    .align 3
    .global src
    .type src, @object
src:
    .dword 0x1122334455667788
    .size src, 8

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
