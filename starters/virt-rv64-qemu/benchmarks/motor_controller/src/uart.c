/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#include "hfim.h"
#include "uart.h"

static volatile uint8_t *const uart = (volatile uint8_t *)0x10000000UL;
static volatile const uint64_t *const mtime = (volatile uint64_t *)0x0200bff8UL;

void uart_enable_fifo(void)
{
    uart[2] = 1;
}

static void wait_for(unsigned mask)
{
    // QEMU virt's 10 MHz timer gives a disconnected peer 60 guest seconds.
    uint64_t start = *mtime;
    while (!(uart[5] & mask)) {
        if (*mtime - start >= 600000000ULL)
            fim_exit(FIM_EXIT_FAILURE);
    }
}

uint8_t uart_read(void)
{
    wait_for(1);
    return uart[0];
}

void uart_write(uint8_t byte)
{
    wait_for(0x20);
    uart[0] = byte;
}
