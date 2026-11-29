/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * FIM Test Benchmark: matrix multiply (aarch64)
 * Uses fim_exit.h - pure C, no arch-specific code in the benchmark.
 */
#include "fim_exit.h"

#define N 16

volatile int A[N*N];
volatile int B[N*N];
volatile int C[N*N];  /* observable output */

void _start(void) {
    /* Init matrices */
    for (int i = 0; i < N*N; i++) {
        A[i] = i + 1;
        B[i] = (i * 3) + 1;
    }

    fim_init();

    /* C = A * B */
    for (int i = 0; i < N; i++) {
        for (int j = 0; j < N; j++) {
            int sum = 0;
            for (int k = 0; k < N; k++) {
                sum += A[i*N + k] * B[k*N + j];
            }
            C[i*N + j] = sum;
        }
    }

    fim_exit(0);
}
