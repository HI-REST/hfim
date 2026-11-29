/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * dotprod_f64 - double-precision dot product.
 *
 * Exercises the floating-point register file (f0-f31 on RV64 with the D
 * extension) so a campaign can verify float-register injection actually
 * touches `state_dump.json::registers.float.fN`.
 *
 * Observable: `volatile double result[N_OUT]` - N_OUT partial dot-product
 * sums. With no faults the sum is the same for every slot
 * (recomputed redundantly) so a single-bit flip in a float register
 * during the accumulation surfaces as a divergent slot in `result`.
 *
 * Kept tiny (N=8 inputs, N_OUT=8 redundant runs) so each gem5 injection
 * finishes in under a minute on AtomicSimpleCPU.
 */

#include "fim_exit.h"

#define N      8
#define N_OUT  8

static const double a[N] = {
    1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0,
};
static const double b[N] = {
    8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0,
};

volatile double result[N_OUT];

int main(void) {
    fim_init();

    for (int k = 0; k < N_OUT; k++) {
        double acc = 0.0;
        for (int i = 0; i < N; i++) {
            acc = acc + a[i] * b[i];   /* exercises FMUL/FADD on f-regs */
        }
        result[k] = acc;
    }

    fim_exit(0);
}
