/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * Breakpoint witness. Every
 * instruction has a fixed address (bpwitness.lst) and a known execution
 * count, so the golden's per-PC histogram and SP envelope are predicted
 * from this listing before any run.
 *
 *   loop      4 iterations: s0 += 3 each (s0 = 12 at the end)
 *   leaf      a frame of 16 bytes: s0 spilled to 8(sp) and reloaded, the
 *             only live stack slot (the deepest sp is __stack_top - 16)
 *   result    = s0 = 12
 */
    .option norvc
    .option norelax
    .section .text.start, "ax"
    .global _start
_start:
    la    sp, __stack_top
    jal   ra, fim_init
    li    s0, 0
    li    s1, 4
    .global loop
loop:
    addi  s0, s0, 3
    addi  s1, s1, -1
    bnez  s1, loop
    jal   ra, leaf
    la    t3, result
    sd    s0, 0(t3)
    li    a0, 0
    jal   ra, fim_exit
1:  j     1b

    .global leaf
    .type leaf, @function
leaf:
    addi  sp, sp, -16
    .global leaf_sd
leaf_sd:
    sd    s0, 8(sp)
    .global leaf_ld
leaf_ld:
    ld    s0, 8(sp)
    addi  sp, sp, 16
    ret
    .size leaf, . - leaf

    .text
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
2:  j     2b
    .size fim_exit, . - fim_exit

    .bss
    .align 3
    .global result
    .type result, @object
result:
    .dword 0
    .size result, 8
/* The stack is the linker script's: __stack_bottom/__stack_top, 16 KiB after
   .bss (witness/link.ld and the template's startup/riscv64/link.ld). */
