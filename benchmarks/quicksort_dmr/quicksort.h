/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

#ifndef QUICKSORT_H
#define QUICKSORT_H

#define ARRAY_ELEMENTS 8192

#define INJECT_FAULTS 0
#define TIME_PROFILING 0
#define MAX_RUNS 1200

// DMR arrays
extern int64_t array_dmr_1[ARRAY_ELEMENTS];
extern int64_t array_dmr_2[ARRAY_ELEMENTS];

// Main arrays
extern int64_t array[ARRAY_ELEMENTS];
extern int64_t golden_array[ARRAY_ELEMENTS];

// Counters and error tracking
extern unsigned int cycle_counter;
extern unsigned int block_counter;
extern unsigned int run_counter;
extern unsigned int errors;
extern unsigned int runs_detected;

// Internal state variables
extern unsigned long int ind;
extern int local_errors;
extern int in_block;
extern int seed_value;

// Function declarations
void init(void);
void fill(void);
void test(void);
void check(void);
void send_status(unsigned int cycles);

// Internal helper functions (for DMR implementation)
void quick_sort_dmr(int64_t *A, int len);
//void quick_sort_rev_dmr(int64_t *a, int n);
void quick_sort(int64_t *A, int len);
//void quick_sort_rev(int64_t *a, int n);

#endif /* QUICKSORT_H */
