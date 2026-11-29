/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* Four harts, one stack each, all into main(hartid). */
    .section .text.start
    .globl _start
_start:
    csrr  a0, mhartid
    la    sp, __stack_top
    slli  t0, a0, 12          /* 4 KiB per hart */
    sub   sp, sp, t0
    call  main
1:  j     1b
