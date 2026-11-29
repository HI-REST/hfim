/* SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors */
/* SPDX-License-Identifier: MIT */

/* Rig benchmark: every hart runs an LCG, hart 0 waits for
 * the others and ends the run. result[] is the observable. */
#include <stdint.h>

#define HARTS 4
#define STEPS (1UL << 25)  /* 33.5M, a power of two so STEPS/8 masks */

volatile uint64_t result[HARTS];
volatile uint32_t done[HARTS];
/* In .data, so every load clears it: in .bss a reset kept the last run's 1, and harts 1-3 started before fim_init. */
volatile uint32_t go __attribute__((section(".data"))) = 0;

__attribute__((noinline)) void fim_init(void) { __asm__ volatile("nop"); }
__attribute__((noinline, noreturn)) void fim_exit(int code)
{
    (void)code;
    for (;;) __asm__ volatile("nop");
}

/* Called 7 times by hart 0 only: the PC the breakpoint-mode campaign
 * injects at. A PC that several harts reach together halts the
 * group from several harts at once, and OpenOCD's GDB server then loses
 * stop reports, so the injection PC is a single hart's.
 * Built with -DPROGRESS_ALL_HARTS (rig_bench_all.elf) every hart
 * calls it 7 times, in near lockstep. */
#ifdef PROGRESS_ALL_HARTS
#define PROGRESS_HART(h) 1
#else
#define PROGRESS_HART(h) ((h) == 0)
#endif
__attribute__((noinline)) uint64_t progress(uint64_t a)
{
    __asm__ volatile("nop");
    return a ^ (a >> 29);
}

static void work(uint64_t h)
{
    uint64_t a = h + 1;
    for (uint64_t i = 0; i < STEPS; i++) {
        a = a * 6364136223846793005ULL + 1442695040888963407ULL;
        if (PROGRESS_HART(h) && (i & ((STEPS / 8) - 1)) == 0 && i)
            a = progress(a);
    }
    result[h] = a;
    done[h] = 1;
}

int main(uint64_t hartid)
{
    if (hartid >= HARTS)
        for (;;) __asm__ volatile("wfi");
    if (hartid == 0) {
        for (int i = 0; i < HARTS; i++) { result[i] = 0; done[i] = 0; }
        fim_init();
        go = 1;
    } else {
        while (!go) ;
    }
    work(hartid);
    if (hartid != 0)
        for (;;) __asm__ volatile("nop");
    for (int i = 1; i < HARTS; i++)
        while (!done[i]) ;
    fim_exit(0);
}
