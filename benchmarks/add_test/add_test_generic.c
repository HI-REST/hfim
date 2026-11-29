/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM Test Benchmark: add_test
 *
 * Normal C code. User just writes main(), includes fim.h.
 * The startup asm + linker script handle the rest.
 *
 * Build (riscv64):
 *   riscv64-unknown-elf-gcc -O1 -nostdlib -static \
 *     -T riscv64_bare.ld start_riscv64.S add_test_generic.c \
 *     -o add_test_rv64.elf
 *
 * Build (aarch64):
 *   aarch64-linux-gnu-gcc -O1 -nostdlib -static -ffreestanding \
 *     -T aarch64_bare.ld start_aarch64.S add_test_generic.c \
 *     -o add_test_a64.elf
 */

#include "../fim.h"

#define N 16

volatile int result[N];
volatile int a[N] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
volatile int b[N] = {100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600};

int main(void) {
    fim_init();

    for (int i = 0; i < N; i++) {
        result[i] = a[i] + b[i];
    }

    fim_exit();
}
