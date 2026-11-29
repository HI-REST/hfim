/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

// cache_profiling.h
#ifndef CACHE_PROFILING_H
#define CACHE_PROFILING_H

#include "kernelsdk.h"

// Events for performance counters
#define L1_ICACHE_ACCESS       0x1
#define L1_ICACHE_MISS         0x2
#define L1_DCACHE_READ_ACCESS  0xC
#define L1_DCACHE_READ_MISS    0xD
#define L1_DCACHE_WRITE_ACCESS 0xE
#define L1_DCACHE_WRITE_MISS   0xF

typedef struct {
    int64_t icache_access;
    int64_t icache_miss;
    int64_t dcache_read_access;
    int64_t dcache_read_miss;
    int64_t dcache_write_access;
    int64_t dcache_write_miss;
} cache_stats_t;

// Function to setup HPM counters in M-mode (call before switching to S-mode)
void setup_cache_profiling_m_mode(void);

// Functions to use in S-mode
void init_cache_profiling(void);
void reset_cache_counters(void);
cache_stats_t collect_cache_stats(void);
void print_cache_stats(cache_stats_t *stats);

#endif // CACHE_PROFILING_H

