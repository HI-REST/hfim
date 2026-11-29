/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* Minimal AArch64 startup for QEMU virt bare-metal */
.section .text.start
.global _start
_start:
    ldr x0, =__stack_top
    mov sp, x0
    bl main
1:  wfi
    b 1b
