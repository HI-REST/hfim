/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/**
 * QEMU C906 Simulation - Benchmark Template
 * 
 * Replace TEMPLATE_BENCHMARK with your benchmark name.
 * Add your benchmark code in the marked section.
 */

#include "kernelsdk.h"
#include "uart.h"
#include "clock-init.h"

/* Simple string output */
static void print_str(const char *str) {
    while (*str) {
        uart_putc(uart0_ctl, *str++);
    }
}

/* Print hex number */
static void print_hex(unsigned long val) {
    char buf[17];
    int i;
    for (i = 15; i >= 0; i--) {
        int digit = val & 0xF;
        buf[i] = (digit < 10) ? ('0' + digit) : ('a' + digit - 10);
        val >>= 4;
    }
    buf[16] = '\0';
    print_str("0x");
    print_str(buf);
}

int main(void) {
    /* Initialize clock and UART */
    sys_clock_init();
    uart0_ctl = uart_init(0, 1);
    
    print_str("\n=== TEMPLATE_BENCHMARK ===\n");
    print_str("QEMU C906 Simulation\n\n");
    
    /* ================================== */
    /* YOUR BENCHMARK CODE HERE           */
    /* ================================== */
    
    print_str("Hello from QEMU C906!\n");
    
    /* Example: print a value */
    print_str("Test value: ");
    print_hex(0xDEADBEEF);
    print_str("\n");
    
    /* ================================== */
    /* END BENCHMARK CODE                 */
    /* ================================== */

    print_str("\n=== Benchmark Complete ===\n");

    /* Exit with success - replace with FIM_EXIT_FAILURE if benchmark detected error */
    fim_exit(FIM_EXIT_SUCCESS);
}
