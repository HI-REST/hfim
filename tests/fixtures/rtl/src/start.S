/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* PicoRV32 bare-metal start: the core resets to 0x0 with every register
 * undefined. Set the stack, zero .bss, call main; main ends in fim_exit(). */
    .section .text.start
    .globl _start
_start:
    la   sp, __stack_top
    la   t0, __bss_start
    la   t1, __bss_end
1:  bgeu t0, t1, 2f
    sw   zero, 0(t0)
    addi t0, t0, 4
    j    1b
2:  call main
    li   a0, 2              /* main returned: FIM_EXIT_CRASH */
    call fim_exit
3:  j    3b
