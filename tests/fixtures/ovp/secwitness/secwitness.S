/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Section witness for the OVP backend: one word in each of .rodata, .bss and the static stack
 * reservation [__stack_bottom, __stack_top), with labelled reads and writes
 * so a fault at instruction N (N-1 retired) lands before or after each.
 *
 *   N=1-2   la sp, __stack_top
 *   N=3     jal fim_init            (fim_init reached with 3 retired)
 *   N=4     ret                     (fim_init)
 *   N=5-6   la t2, rconst           (.rodata)
 *   N=7     ld t0, 0(t2)            the only read of rconst
 *   N=8-9   la t3, bvar             (.bss, zero at load)
 *   N=10    ld t1, 0(t3)            bvar read before any write
 *   N=11-12 la t4, obs
 *   N=13    sd t0, 0(t4)            obs[0] = rconst
 *   N=14    sd t1, 8(t4)            obs[1] = bvar as first read
 *   N=15    li t5, 0x77
 *   N=16    sd t5, 0(t3)            bvar = 0x77
 *   N=17    ld t6, 0(t3)            bvar read after the write
 *   N=18    sd t6, 16(t4)           obs[2] = bvar
 *   N=19    addi sp, sp, -16
 *   N=20-21 li a1, 0x5aa5
 *   N=22    sd a1, 8(sp)            stack slot __stack_top - 8 = 0x5aa5
 *   N=23    ld a2, 8(sp)            the slot read back
 *   N=24    sd a2, 24(t4)           obs[3] = the slot
 *   N=25    addi sp, sp, 16
 *   N=26    li a0, 0
 *   N=27    jal fim_exit            (fim_exit reached with 27 retired)
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, __stack_top
    jal   ra, fim_init
    la    t2, rconst
    ld    t0, 0(t2)
    la    t3, bvar
    ld    t1, 0(t3)
    la    t4, obs
    sd    t0, 0(t4)
    sd    t1, 8(t4)
    li    t5, 0x77
    sd    t5, 0(t3)
    ld    t6, 0(t3)
    sd    t6, 16(t4)
    addi  sp, sp, -16
    li    a1, 0x5aa5
    sd    a1, 8(sp)
    ld    a2, 8(sp)
    sd    a2, 24(t4)
    addi  sp, sp, 16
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

    .section .rodata
    .align 3
    .global rconst
    .type rconst, @object
rconst:
    .dword 0xa1b2c3d4e5f60718
    .size rconst, 8

    .bss
    .align 3
    .global bvar
    .type bvar, @object
bvar:
    .dword 0
    .size bvar, 8
    .global obs
    .type obs, @object
obs:
    .space 32
    .size obs, 32
