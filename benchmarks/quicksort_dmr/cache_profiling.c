/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

// cache_profiling.c
#include "cache_profiling.h"
#include "uart.h"

// Set up performance counters in M-mode before switching to S-mode
void setup_cache_profiling_m_mode(void) {
  
// 1. Inhibit counters initially
    printf("Inhibiting counters...\n");
    write_csr(MCOUNTINHIBIT, 0xFFFFFFFF);
    
    // 2. Reset all performance counters
    printf("Resetting performance counters...\n");
    write_csr(MHPMCOUNTER3, 0);
    write_csr(MHPMCOUNTER4, 0);
    write_csr(MHPMCOUNTER14, 0);
    write_csr(MHPMCOUNTER15, 0);
    write_csr(MHPMCOUNTER16, 0);
    write_csr(MHPMCOUNTER17, 0);
    
    // 3. Configure performance event selectors
    write_csr(MHPMEVENT3, L1_ICACHE_ACCESS);
    write_csr(MHPMEVENT4, L1_ICACHE_MISS);
    write_csr(MHPMEVENT14, L1_DCACHE_READ_ACCESS);
    write_csr(MHPMEVENT15, L1_DCACHE_READ_MISS);
    write_csr(MHPMEVENT16, L1_DCACHE_WRITE_ACCESS);
    write_csr(MHPMEVENT17, L1_DCACHE_WRITE_MISS);
    
    // 4. Configure counter access permissions
    // Enable all counters to be read from S-mode
    write_csr(MCOUNTEREN, 0xFFFFFFFF);
    
    // Enable all counters to be written from S-mode
    write_csr(MCOUNTERWEN, 0xFFFFFFFF);
    
    // Enable counters to be read from U-mode (if needed)
    write_csr(SCOUNTEREN, 0xFFFFFFFF);
    
    // 5. Enable performance monitoring in all modes (clear the inhibit bits)
    uint64_t mxstatus = read_csr(MXSTATUS);
    mxstatus &= ~(MXSTATUS_PMDU | MXSTATUS_PMDS | MXSTATUS_PMDM);
    write_csr(MXSTATUS, mxstatus);
    
    // 6. Enable counters to count
    write_csr(MCOUNTINHIBIT, 0);
    
}
// This function is now simpler - just reset S-mode counters
void init_cache_profiling(void) {
    // Just reset counters in S-mode
    reset_cache_counters();
}

// Reset counters in S-mode
void reset_cache_counters(void) {
    // Reset all HPM counters to zero using S-mode CSRs
    write_csr(SHPMCOUNTER3, 0);
    write_csr(SHPMCOUNTER4, 0);
    write_csr(SHPMCOUNTER14, 0);
    write_csr(SHPMCOUNTER15, 0);
    write_csr(SHPMCOUNTER16, 0);
    write_csr(SHPMCOUNTER17, 0);
   
}

// Modified collect_cache_stats for S-mode only
cache_stats_t collect_cache_stats(void) {
    cache_stats_t stats;
    
    // Read counter values using S-mode CSRs
    stats.icache_access = read_csr(SHPMCOUNTER3);
    stats.icache_miss = read_csr(SHPMCOUNTER4);
    stats.dcache_read_access = read_csr(SHPMCOUNTER14);
    stats.dcache_read_miss = read_csr(SHPMCOUNTER15);
    stats.dcache_write_access = read_csr(SHPMCOUNTER16);
    stats.dcache_write_miss = read_csr(SHPMCOUNTER17);
    
    // For D-Cache write access/miss, we need a different approach in S-mode
    // Since we can't reconfigure counters from S-mode, 
    // we'll estimate or track separately in the benchmark code
    
    // For now, set to 0 or use estimated values
    //stats.dcache_write_access = 0; // Can be estimated based on algorithm knowledge
    //stats.dcache_write_miss = 0;   // Can be estimated based on algorithm knowledge
    
    //int64_t total_access = stats.icache_access + stats.dcache_read_access;
    //int64_t total_miss = stats.icache_miss + stats.dcache_read_miss;
    
    return stats;
}

void print_cache_stats(cache_stats_t *stats) {
    printf("===== CACHE PROFILING RESULTS =====\n");

    // I-Cache stats
    printf("I-Cache Access: %lld\n", stats->icache_access);
    printf("I-Cache Miss: %lld\n", stats->icache_miss);

    printf("D-Cache Read Access: %lld\n", stats->dcache_read_access);
    printf("D-Cache Read Miss: %lld\n", stats->dcache_read_miss);

    printf("D-Cache Write Access: %lld\n", stats->dcache_write_access);
    printf("D-Cache Write Access: %lld\n", stats->dcache_write_miss);
    printf("==================================\n");
}

