/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/*
 * add_test - adds two arrays element-wise.
 *
 * This is what a user writes. Normal C, nothing special.
 * Just include fim_exit.h and call fim_init() / fim_exit().
 */

#include "fim_exit.h"

#define N 16

volatile int result[N];
volatile int a[N] = {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16};
volatile int b[N] = {100,200,300,400,500,600,700,800,900,1000,1100,1200,1300,1400,1500,1600};

int main(void) {
    fim_init();

    for (int i = 0; i < N; i++) {
        result[i] = a[i] + b[i];
    }

    fim_exit(0);
}
