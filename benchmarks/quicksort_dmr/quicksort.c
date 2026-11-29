/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#include "kernelsdk.h"
#include "quicksort.h"
#include "uart.h"


// Define all variables declared in header
int64_t array_dmr_1[ARRAY_ELEMENTS];
int64_t array_dmr_2[ARRAY_ELEMENTS];
int64_t array[ARRAY_ELEMENTS];
int64_t golden_array[ARRAY_ELEMENTS];

// Storage for test result
int64_t array_forward_result[ARRAY_ELEMENTS];

unsigned int cycle_counter;
unsigned int block_counter;
unsigned int run_counter;
unsigned int errors;
unsigned int runs_detected;

unsigned long int ind = 0;
int local_errors = 0;
int in_block = 0;
int seed_value = -1;

//*****************************************************************************
//
// Quick sort code from http://rosettacode.org/wiki/Sorting_algorithms/Quicksort#C
//
//*****************************************************************************

void quick_sort_dmr(int64_t *A, int len) {
   if (len < 2) return;

   int pivot = A[len / 2];

   int i, j;
   for (i = 0, j = len - 1; ; i++, j--) {
     while (A[i] < pivot) i++;
     while (A[j] > pivot) j--;

     if (i >= j) break;

     int temp = A[i];
     A[i]     = A[j];
     A[j]     = temp;
   }

   quick_sort_dmr(A, i);
   quick_sort_dmr(A + i, len - i);
}

/*void quick_sort_rev_dmr(int64_t *a, int n) {
   if (n < 2) return;

   int pivot = a[n / 2];
   int i, j;
   for (i = 0, j = n - 1; ; i++, j--) {
       while (a[i] > pivot) i++;
       while (a[j] < pivot) j--;

       if (i >= j) break;
       int temp = a[i];
       a[i]     = a[j];
       a[j]     = temp;
   }
   quick_sort_rev_dmr(a, i);
   quick_sort_rev_dmr(a + i, n - i);
}*/

// DMR quicksort: if there's a difference in the duplications,
// calculate one more time both arrays
void quick_sort (int64_t *A, int len) {
   // Save original input for potential recomputation
   int64_t array_original[ARRAY_ELEMENTS];
   for (int i = 0; i < len; i++) {
       array_original[i] = A[i];
       array_dmr_1[i] = A[i];
       array_dmr_2[i] = A[i];
   }

   quick_sort_dmr(array_dmr_1, len);
   quick_sort_dmr(array_dmr_2, len);

   int diff = 0;
   int i = 0;

   for (i = 0; i < len; i++) {
       if (array_dmr_1[i] != array_dmr_2[i]) {
           diff++;
       }
       else {
           A[i] = array_dmr_1[i];
       }
   }

   // If different return the new run (A)
   if (diff) {
    runs_detected += 1;
       // Restore original input before recomputing
       for (i = 0; i < len; i++) {
           A[i] = array_original[i];
       }
       quick_sort_dmr(A, len);
   }

   local_errors += diff; // THIS SHOULDNT SUM ONTO LOCAL ERRORS, WE SHOULDNT EVEN CONSIDER LOCAL ERRORS ON THIS BENCHMARK
}

/*void quick_sort_rev (int64_t *a, int n) {
   // Save original input for potential recomputation
   int64_t array_original[ARRAY_ELEMENTS];
   for (int i = 0; i < n; i++) {
       array_original[i] = a[i];
       array_dmr_1[i] = a[i];
       array_dmr_2[i] = a[i];
   }

   quick_sort_rev_dmr(array_dmr_1, n);
   quick_sort_rev_dmr(array_dmr_2, n);

   int diff = 0;
   int i = 0;

   for (i = 0; i < n; i++) {
       if (array_dmr_1[i] != array_dmr_2[i]) {
           diff++;
       }
       else {
           a[i] = array_dmr_1[i];
       }
   }

   // If different return the new run (a)
   if (diff) {
       // Restore original input before recomputing
       for (i = 0; i < n; i++) {
           a[i] = array_original[i];
       }
       quick_sort_rev_dmr(a, n);
   }

   local_errors += diff;
}*/

// Initialize arrays with random values
void init(void) {
    int i = 0;
    unsigned long int seed = block_counter * 1000;

    // Use deterministic seed based on block_counter for reproducibility
    for (i = 0; i < ARRAY_ELEMENTS; i++) {
        // Generate pseudo-random values
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFFFFFFFFFF;
        int64_t val = (int64_t)(seed % 10000);
        
        array[i] = val;
        array_dmr_1[i] = val;
        array_dmr_2[i] = val;
        golden_array[i] = val;
    }
}

// Fill golden array with correct sorted result
void fill(void) {
    int n = ARRAY_ELEMENTS;
    
    // Compute the golden array for forward sort
    // Make copy to avoid modifying the original
    for (int i = 0; i < n; i++) {
        golden_array[i] = array[i];
    }
    
    // Sort forward (ascending)
    quick_sort_dmr(golden_array, n);
}

// Test function: run quicksort on the array
void test(void) {
    int n = ARRAY_ELEMENTS;
    
    // Reset local_errors for this test
    local_errors = 0;
    
    // Run forward sort (ascending)
    quick_sort(array, n);
    
    // Save forward sort result
    for (int i = 0; i < n; i++) {
        array_forward_result[i] = array[i];
    }
}

// Check function: verify the sorted array matches the golden array
void check(void) {
    int num_of_errors = 0;
    int i = 0;

    // Check forward sort (ascending) result
    for (i = 0; i < ARRAY_ELEMENTS; i++) {
        if (golden_array[i] != array_forward_result[i]) {
            num_of_errors++;
        }
    }

    errors += num_of_errors;
    errors += local_errors; // THIS SHOULDNT SUM ONTO ERRORS, WE SHOULDNT EVEN CONSIDER LOCAL ERRORS ON THIS BENCHMARK

#if INJECT_FAULTS
    if (block_counter == 5 && run_counter == 10) {
        printf("Injecting errors for testing\n");
        errors = 2;
    }

    if (block_counter >= 13 && run_counter == 10) {
        printf("Injecting hang at block %d\n", block_counter);
        while(1) {
            for (volatile int i = 0; i < 1000000; i++);
        }
    }
#endif
}

// Send status/logging function
void send_status(unsigned int cycles) {
    // BLOCK RUN CYCLES ERRORS
    //printf("%u\t%u\t%u\t%u\n", block_counter, run_counter, cycles, errors);
    printf("%u\t%u\t%u\t%u\t%u\n", block_counter, run_counter, cycles, runs_detected, errors);

}
