/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * sum - add a fixed array of 32 integers (155), the program of the first
 * RTL check, written against the HFIM contract: the window between
 * fim_init() and fim_exit(), and `result` compared with the golden run.
 */

#include "hfim.h"

#define N 32

static const int data[N] = {3, 1, 4, 1, 5, 9, 2, 6, 5, 3, 5, 8, 9, 7, 9, 3,
                            2, 3, 8, 4, 6, 2, 6, 4, 3, 3, 8, 3, 2, 7, 9, 5};

volatile int result;

int main(void) {
    fim_init();
    int sum = 0;
    for (int i = 0; i < N; i++)
        sum += data[i];
    result = sum;
    fim_exit(FIM_EXIT_SUCCESS);
}
