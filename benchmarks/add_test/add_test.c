/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM Test Benchmark: add_test
 *
 * Simple computation: adds two arrays element-wise into a result array.
 * Designed as a minimal FIM-compatible benchmark.
 *
 * FIM contract:
 *   - fim_init(): called before computation (FIM captures instruction count here)
 *   - fim_exit(): called after computation (halts QEMU via sifive_test device)
 *   - result[] is the observable output for SDC detection
 */

typedef unsigned int uint32_t;

#define N 16

/* Observable output - FIM reads this via GDB to detect SDC */
volatile int result[N];

/* Input arrays */
volatile int a[N] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
volatile int b[N] = {100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600};

/* FIM markers - called by name, resolved from ELF symbol table */
void __attribute__((noinline)) fim_init(void) {
    /* FIM captures instruction count at this point */
    asm volatile("" ::: "memory");
}

void __attribute__((noreturn)) fim_exit(void) {
    /* Halt QEMU via sifive_test device (virt machine) */
    *(volatile uint32_t *)0x100000 = 0x5555;
    while (1) {}
}

void _start(void) {
    /* Signal FIM: computation starts here */
    fim_init();

    /* The actual computation - add arrays element-wise */
    for (int i = 0; i < N; i++) {
        result[i] = a[i] + b[i];
    }

    /* Signal FIM: computation complete, halt QEMU */
    fim_exit();
}
