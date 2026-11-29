/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM Test Benchmark: add_test (aarch64)
 *
 * Same as RISC-V version but for ARM64.
 * Uses PSCI SYSTEM_OFF for fim_exit (standard for aarch64 virt machine).
 */

typedef unsigned int uint32_t;
typedef unsigned long uint64_t;

#define N 16

volatile int result[N];
volatile int a[N] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
volatile int b[N] = {100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600};

void __attribute__((noinline)) fim_init(void) {
    asm volatile("" ::: "memory");
}

void __attribute__((noreturn)) fim_exit(void) {
    /* PSCI SYSTEM_OFF via HVC */
    register uint64_t x0 asm("x0") = 0x84000008;
    asm volatile("hvc #0" : : "r"(x0));
    while (1) {}
}

void _start(void) {
    fim_init();

    for (int i = 0; i < N; i++) {
        result[i] = a[i] + b[i];
    }

    fim_exit();
}
