/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * sum_dmr - the sum of benchmarks/sum computed twice (duplication with
 * comparison). Copies that disagree end the run with fim_exit(1): HFIM
 * classifies it `detected`. A fault that corrupts both copies alike, or
 * lands after the comparison, is still `sdc` when `result` is wrong.
 */

#include "hfim.h"

#define N 32

static const int data[N] = {3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 8, 9, 7, 9, 3,
                            2, 3, 8, 4, 6, 2, 6, 4, 3, 3, 8, 3, 2, 7, 9, 5};

volatile int result;
volatile int copy_a, copy_b;

static __attribute__((noinline)) int sum(const int *v) {
    int s = 0;
    for (int i = 0; i < N; i++)
        s += v[i];
    return s;
}

int main(void) {
    fim_init();
    copy_a = sum(data);
    copy_b = sum(data);
    if (copy_a != copy_b)
        fim_exit(FIM_EXIT_FAILURE);     /* copies disagree: detected */
    result = copy_a;
    fim_exit(FIM_EXIT_SUCCESS);
}
