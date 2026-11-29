/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* hfim ESP32-C3 station benchmark: an LCG folded into
 * result[], the observable. fim_init/fim_exit mark the window, progress()
 * is the PC the breakpoint-mode campaign injects at (38 hits). */
#include <stdint.h>
#include <stdio.h>

#define N 64
#define STEPS 20000000UL

volatile uint32_t result[N];

__attribute__((noinline)) void fim_init(void) { __asm__ volatile("nop"); }

__attribute__((noinline, noreturn)) void fim_exit(int code)
{
    (void)code;
    for (;;) __asm__ volatile("nop");
}

__attribute__((noinline)) uint32_t progress(uint32_t a)
{
    __asm__ volatile("nop");
    return a ^ (a >> 13);
}

void app_main(void)
{
    for (int i = 0; i < N; i++)
        result[i] = 0;
    printf("c3_bench start\n");
    fim_init();
    uint32_t a = 1;
    for (uint32_t i = 0; i < STEPS; i++) {
        a = a * 1664525u + 1013904223u;
        if ((i & 0x7FFFF) == 0 && i)
            a = progress(a);
        result[i % N] ^= a;
    }
    printf("c3_bench done %08lx\n", (unsigned long)result[0]);
    fim_exit(0);
}
