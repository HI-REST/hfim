/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#include "hfim.h"

volatile uint32_t sequence[32];

int main(void)
{
    uint32_t current = 0, next = 1;
    fim_init();
    for (unsigned i = 0; i < 32; ++i) {
        sequence[i] = current;
        uint32_t sum = current + next;
        current = next;
        next = sum;
    }
    fim_exit(0);
}
