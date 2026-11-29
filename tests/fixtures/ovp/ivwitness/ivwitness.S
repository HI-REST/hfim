/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Inverted-cell byte witness.
 * The cell is bit 3 of byte 0 of the 8-byte word `cell` (zero at load).
 * After the fault's instant (fault_point, N=10) the program stores a byte
 * at the other end of the word, then the affected byte twice, the second
 * time with the value the cell then holds, reading the whole word after
 * each store:
 *
 *   N=1-2   la sp, __stack_top
 *   N=3     jal fim_init            (fim_init reached with 3 retired)
 *   N=4     ret                     (fim_init)
 *   N=5-6   la t2, cell
 *   N=7-8   la t3, obs
 *   N=9     li t0, 0x11
 *   N=10    sb t0, 7(t2)            byte 7 = 0x11 (not the cell's byte)
 *   N=11    ld t1, 0(t2)
 *   N=12    sd t1, 0(t3)            obs[0]
 *   N=13    sb zero, 0(t2)          byte 0 = 0x00 (the cell's byte)
 *   N=14    ld t1, 0(t2)
 *   N=15    sd t1, 8(t3)            obs[1]
 *   N=16    li t0, 0x08
 *   N=17    sb t0, 0(t2)            byte 0 = 0x08
 *   N=18    ld t1, 0(t2)
 *   N=19    sd t1, 16(t3)           obs[2]
 *   N=20    li a0, 0
 *   N=21    jal fim_exit            (fim_exit reached with 21 retired)
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, __stack_top
    jal   ra, fim_init
    la    t2, cell
    la    t3, obs
    li    t0, 0x11
    .global fault_point
fault_point:
    sb    t0, 7(t2)
    ld    t1, 0(t2)
    sd    t1, 0(t3)
    sb    zero, 0(t2)
    ld    t1, 0(t2)
    sd    t1, 8(t3)
    li    t0, 0x08
    sb    t0, 0(t2)
    ld    t1, 0(t2)
    sd    t1, 16(t3)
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
    .global cell
    .type cell, @object
cell:
    .dword 0
    .size cell, 8
    .global obs
    .type obs, @object
obs:
    .space 24
    .size obs, 24
