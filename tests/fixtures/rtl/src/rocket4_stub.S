/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
 * SPDX-License-Identifier: MIT
 *
 * rocket4_stub_riscv64.elf: the symbols an RTL campaign on rocket4 (hfim-sim-rtl
 * 0.9.0) resolves, laid out as zephyr_pi links them (at 0x81200000, entry there,
 * nothing at the reset address 0x80000000: the testbench writes the jump). The
 * unit tests answer for the testbench; this program is not meant to run. */
    .section .text, "ax"
    .globl _start, fim_init, fim_exit, test_thread, z_fatal_error
    .type fim_init, @function
    .type fim_exit, @function
    .type test_thread, @function
    .type z_fatal_error, @function
_start:
    j fim_init
fim_init:
    nop
    j test_thread
test_thread:
    addi sp, sp, -16
    addi sp, sp, 16
    j fim_exit
z_fatal_error:
    j z_fatal_error
fim_exit:
    wfi
    j fim_exit

    .section .data, "aw"
    .balign 8
    .globl result, fim_cpu_hart
    .type result, @object
    .size result, 8
result:
    .dword 0
    .type fim_cpu_hart, @object
    .size fim_cpu_hart, 16
fim_cpu_hart:
    .word 0, 1, 2, 3
