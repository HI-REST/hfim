/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM Test Benchmark: add_test (portable RISC-V)
 *
 * Self-contained: no SDK, no CRT, no linker script.
 * Works with: qemu-system-riscv64 -M virt -cpu rv64 -bios none -kernel
 *
 * Compile:
 *   riscv64-elf-gcc -march=rv64g -mabi=lp64d -nostdlib -nostartfiles -static \
 *     -Wl,-Ttext=0x80000000 -O1 -o add_test.elf add_test_portable.c
 */

typedef unsigned int uint32_t;
#define N 16

volatile int result[N];
volatile int a[N] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
volatile int b[N] = {100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600};

void __attribute__((noinline)) fim_init(void) {
    asm volatile("" ::: "memory");
}

void __attribute__((noreturn)) fim_exit(void) {
    *(volatile uint32_t *)0x100000 = 0x5555;
    while (1) { asm volatile("wfi"); }
}

void __attribute__((noinline)) compute(void) {
    for (int i = 0; i < N; i++) {
        result[i] = a[i] + b[i];
    }
}

void _start(void) __attribute__((naked));
void _start(void) {
    /* Set sp to end of RAM (256M = 0x90000000) */
    asm volatile(
        "li sp, 0x90000000\n"
        "call _main\n"
        "1: wfi\n"
        "j 1b\n"
    );
}

void _main(void) {
    fim_init();
    compute();
    fim_exit();
}
