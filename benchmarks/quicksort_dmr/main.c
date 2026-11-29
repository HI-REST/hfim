/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/**
 * Quicksort DMR Benchmark - QEMU Version
 * 
 * Simplified version that runs in M-mode without MMU/cache setup
 * for QEMU virt machine compatibility.
 */

#include "kernelsdk.h"
#include "uart.h"
#include "clock-init.h"
#include "quicksort.h"

void print_str(const char *str) {
    while (*str != '\0') {
        uart_putc(uart0_ctl, *str++);
    }
}

void print_dec(unsigned long val) {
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

/* Read cycle counter */
static inline uint64_t read_cycles(void) {
    uint64_t cycles;
    asm volatile("rdcycle %0" : "=r"(cycles));
    return cycles;
}

int main(void) {
    sys_clock_init();
    uart0_ctl = uart_init(0, 1);

    print_str("\n");
    print_str("========================================\n");
    print_str(" Quicksort DMR Benchmark (QEMU)\n");
    print_str("========================================\n");
    print_str("\n");

    /* Initialize benchmark */
    print_str("Initializing data...\n");
    init();
    fill();

    print_str("Array size: ");
    print_dec(ARRAY_ELEMENTS);
    print_str(" elements\n\n");

    /* Mark start of fault injection window */
    fim_init();  /* FIM framework uses this as injection window start */

    /* Run quicksort DMR version */
    print_str("Running quicksort (DMR)...\n");

    uint64_t start_cycles = read_cycles();
    
    quick_sort_dmr(array_dmr_1, ARRAY_ELEMENTS);
    
    uint64_t end_cycles = read_cycles();
    uint64_t total_cycles = end_cycles - start_cycles;

    print_str("Quicksort complete!\n");
    print_str("Cycles: ");
    print_dec(total_cycles);
    print_str("\n");

    /* Verify result */
    print_str("\nVerifying sort...\n");
    int sorted = 1;
    for (int i = 1; i < ARRAY_ELEMENTS; i++) {
        if (array_dmr_1[i-1] > array_dmr_1[i]) {
            sorted = 0;
            print_str("ERROR: Not sorted at index ");
            print_dec(i);
            print_str("\n");
            break;
        }
    }

    print_str("\n=== Benchmark Complete ===\n");

    if (sorted) {
        print_str("VERIFICATION PASSED!\n");
        fim_exit(FIM_EXIT_SUCCESS);
    } else {
        print_str("VERIFICATION FAILED!\n");
        fim_exit(FIM_EXIT_FAILURE);
    }
}
