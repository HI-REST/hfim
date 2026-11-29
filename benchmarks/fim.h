/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM instrumentation header - include in your benchmark.
 *
 * Provides:
 *   fim_init()  - marks start of computation (call before your code)
 *   fim_exit()  - halts QEMU (call when done)
 *
 * Works on: riscv64, aarch64, arm32
 */
#ifndef FIM_H
#define FIM_H

typedef unsigned int   fim_uint32_t;
typedef unsigned long  fim_uint64_t;

static void __attribute__((noinline)) fim_init(void) {
    __asm__ volatile("" ::: "memory");
}

static void __attribute__((noreturn, noinline)) fim_exit(void) {
#if defined(__riscv)
    /* sifive_test device on QEMU riscv virt: write 0x5555 → shutdown */
    *(volatile fim_uint32_t *)0x100000 = 0x5555;
#elif defined(__aarch64__)
    /* PSCI SYSTEM_OFF via HVC on QEMU aarch64 virt */
    register fim_uint64_t x0 __asm__("x0") = 0x84000008;
    __asm__ volatile("hvc #0" : : "r"(x0));
#elif defined(__arm__)
    /* ARM semihosting SYS_EXIT */
    __asm__ volatile("mov r0, #0x18\n\tsvc #0x123456");
#else
    #error "Unsupported architecture for fim_exit()"
#endif
    while (1) { __asm__ volatile("" ::: "memory"); }
}

#endif /* FIM_H */
