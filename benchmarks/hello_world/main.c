/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/**
 * Hello World - QEMU C906 Simulation Test
 * 
 * Simple test to verify the simulation framework works.
 */

#include "kernelsdk.h"
#include "uart.h"
#include "clock-init.h"

static void print_str(const char *str) {
    while (*str) {
        uart_putc(uart0_ctl, *str++);
    }
}

static void print_dec(unsigned long val) {
    char buf[21];
    int i = 20;
    buf[i] = '\0';
    if (val == 0) {
        buf[--i] = '0';
    } else {
        while (val > 0) {
            buf[--i] = '0' + (val % 10);
            val /= 10;
        }
    }
    print_str(&buf[i]);
}

int main(void) {
    sys_clock_init();
    uart0_ctl = uart_init(0, 1);
    
    print_str("\n");
    print_str("========================================\n");
    print_str("  Hello from QEMU C906 Simulation!\n");
    print_str("========================================\n");
    print_str("\n");
    
    /* Simple computation test */
    print_str("Running computation test...\n");
    
    unsigned long sum = 0;
    for (int i = 1; i <= 100; i++) {
        sum += i;
    }
    
    print_str("Sum of 1 to 100 = ");
    print_dec(sum);
    print_str(" (expected: 5050)\n");
    
    if (sum == 5050) {
        print_str("\nTEST PASSED!\n");
        print_str("\n=== Done ===\n");
        fim_exit(FIM_EXIT_SUCCESS);
    } else {
        print_str("\nTEST FAILED!\n");
        print_str("\n=== Done ===\n");
        fim_exit(FIM_EXIT_FAILURE);
    }
}
