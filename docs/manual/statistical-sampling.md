# Statistical sampling

A campaign with a `sampling:` block estimates the rate of an outcome (SDC by default) to a margin you choose, at a confidence you choose, and stops at the first checkpoint where the estimate reaches that margin. `num_injections` becomes the cap: the most injections the campaign runs when the margin is not reached first.

Without the block a campaign behaves exactly as before: same fault list, same runs, same files.

## Keys

```yaml
num_injections: 20000      # the cap
sampling:
  margin: 0.01             # stop when the interval half-width is at most 1 percentage point
  confidence: 0.95
  outcome: sdc             # sdc, masked, detected, crash, timeout, failure, or all
  min_injections: 300      # first checkpoint
  batch: 200               # injections between checkpoints
  strata: by_size          # none or by_size
  interval: wilson         # wilson or clopper_pearson
```

| Key | Values | Default |
|---|---|---|
| `margin` | number in (0, 0.5) | `0.01` |
| `confidence` | number in (0, 1) | `0.95` |
| `outcome` | `sdc`, `masked`, `detected`, `crash`, `timeout`, a target-specific outcome such as `latent_clean` or `ecc_false_correct`, `failure` (every outcome other than `masked`), `all` (every outcome must reach the margin) | `sdc` |
| `min_injections` | integer, at most the cap | `300` |
| `batch` | integer | `200` |
| `strata` | `none`, `by_size` | `by_size` |
| `interval` | `wilson`, `clopper_pearson` | `wilson` |

The terms [margin](../reference/glossary.md), [confidence](../reference/glossary.md), [stratum](../reference/glossary.md), [contiguous prefix](../reference/glossary.md) and [stop index](../reference/glossary.md) are defined in the glossary.

Zone sizes are never written in the campaign file. HFIM measures them: register zones from the register list and width, memory zones from the ELF section or symbol, cache zones from the cache geometry. The sizes are written in the report.

## How a campaign stops

1. The fault list is drawn up front from the seed, `num_injections` entries long, exactly as a fixed campaign draws it.
2. The injections run in index order. With several workers they run concurrently, but the decision only ever looks at the longest run of completed injections that starts at index 0 (the [contiguous prefix](../reference/glossary.md)).
3. At fixed checkpoints, `min_injections`, then every `batch` injections, then the cap, the campaign computes the interval of the monitored outcome over the prefix. The first checkpoint where the half-width is at most [`margin`](../reference/glossary.md) is the [stop index](../reference/glossary.md) `k`.
4. Injections past `k` that workers had already started are discarded. The results hold exactly the first `k` entries of the fault list.

![Sixteen injections run by several workers. Injections 1 to 9, 11, 12 and 14 have finished; 10 is still running. The contiguous prefix is 1 to 9, so the checkpoint at 10 is not evaluated yet.](../assets/figures/sampling-prefix-light.svg#only-light)
![Sixteen injections run by several workers. Injections 1 to 9, 11, 12 and 14 have finished; 10 is still running. The contiguous prefix is 1 to 9, so the checkpoint at 10 is not evaluated yet.](../assets/figures/sampling-prefix-dark.svg#only-dark)

Because the checkpoints are fixed in advance and the decision reads only the prefix, the stop index does not depend on the number of workers or on how long each injection takes. A stopped campaign is the fixed campaign of `k` injections with the same seed: its fault list is the first `k` entries of that campaign's list, and its results are the same.

Deciding on whichever injections finish first would be biased: crashes and timeouts finish later than masked runs, so an early stop would undercount them. The prefix rule prevents that.

Rows the framework could not classify (`unknown`, `infrastructure_failure`, `error`) are not faults of the system under test. They leave the denominator and are counted separately. Every outcome the classifier gives a run of the system, including the target-specific ones of cache, ECC and tag campaigns, stays in it.

`metadata.json` and `sampling.json` record the rule, the seed, the cap, the checkpoints, the stop index, the stop reason (`margin_reached`, `cap_reached`, `interrupted`, `workers_failed`), the outcome that decided, and how many started injections were discarded.

## The report

For `masked`, `sdc`, `detected`, `crash`, `timeout`, `failure`, and every target-specific outcome the campaign produced, the report gives the count, the rate p, its interval and n. When an outcome was never seen, it also gives the rule-of-three upper bound. It gives the Leveugle sample size at p = 0.5 for the margin and, when the campaign samples without replacement, the finite-population size.

A `cache_level_sweep` campaign spreads its injections over several cache levels. Each level is a zone (a [stratum](../reference/glossary.md)). With `strata: by_size` the report adds a total that weights each zone by its size in bits (Cochran's stratified estimator). The plain pooled rate weights each zone by the injections it received instead, which is a different number when the zones differ in size.

`results.txt` ends with a STATISTICAL SAMPLING section with the same figures.

## Planning a campaign

```console
$ hfim sampling plan --margin 0.01
$ hfim sampling plan --margin 0.01 --confidence 0.99 --population 1000000
```

The command prints the Leveugle sample size. With `--p` it uses an expected rate instead of 0.5, which gives a smaller size when the rate is known to be far from 0.5. It runs nothing.

## Combining campaigns into one total

Separate campaigns, one per zone (registers, `.data`, `.bss`, ...), can be combined into one total weighted by each zone's size in bits:

```console
$ hfim sampling combine results/regs results/data results/bss
$ hfim sampling combine results/* --group .data=data --group .bss=data
$ hfim sampling combine results/* --allocate neyman --margin 0.005
```

The combination is refused unless every campaign has the same binary hash, the same golden run, the same fault model, the same backend, the same `multi_bit_count` and the same injection window. Each campaign must be a single zone of known size. Two campaigns of the same zone (same name, range, size and pinned coordinates) add their injections to that zone; its size counts once. The pinned coordinates are the harts the fault is drawn among (`target_core`), the per-hart slice of a `memory_per_core` target and a fixed `cache_set` or `cache_way`: the report lists them in each zone's `pinned` field, so set 0 and set 1 of a cache, or hart 0 and hart 2, stay separate zones of their own size. A record written before zones listed their pinned coordinates cannot tell a repeat of one zone from two disjoint ones of the same size, so combine refuses two such records of the same name, range and size.

The injection window is compared as the report writes it. In breakpoint mode it names the resolved PC and its golden hits, not how the configuration named the PC, so `inject_at_addr: 0x104` and `inject_at_symbol: kernel` (at 0x104) are one window. A breakpoint record written by an earlier version described a draw that did not run (`breakpoint: a static PC of the window uniformly, ...`, or `one fixed instant (inject_at_addr / inject_at_symbol)` for a fixed PC). It differs from every current breakpoint record, so combine refuses to mix the two and says the older record is the reason: combine it only with records of its own version, or run that campaign again.

`--group` adds a subtotal for each group: the zones given the same name, each weighted by its size within the group. The total, its interval and `--allocate` stay on the original zones, so a total with `--group` is the same as without it. Adding the raw counts of the zones of a group instead would weight them by the injections each received, not by size.

`--allocate neyman` uses the combined campaigns as a pilot and prints how many injections each zone needs for the margin (Neyman allocation); `--allocate proportional` allocates by size alone.

## Finite-population correction

A zone's weight is its size in bits. Its finite-population correction, 1 - n/N, uses a different number: N is the count of distinct faults the zone's draws are uniform over (its bits times its instants, `design_population` in the report). The correction applies only to a zone drawn with `sampling_with_replacement: false`; a draw with replacement gains nothing from a finite N. HFIM states that count for `injection_mode: icount` and for a `timer` or `stepi` window whose `min_instructions` and `max_instructions` are both set. When it cannot, for example for a `timer` window taken from the backend's probes, a `cache_lines: valid` zone or a backend whose harts each have their own window, the zone gets no correction and the report says so in a note. Breakpoint mode gets no correction either: a breakpoint that does not fire is retried with a new PC and hit, drawn without excluding the faults already done, so its rows can repeat a fault (`redraws_on_miss` in the report). Without the correction the variance is overstated, never understated. The stop rule, the campaign report and `hfim sampling combine` apply the same correction, zone by zone, so a combination of zones drawn with and without replacement corrects only the second kind.

## Example output

All output below is copied from campaigns run on the fibonacci benchmark under QEMU, seed 20261209, 8 workers.

### Planning

```console
$ hfim sampling plan --margin 0.01
n = 9604  (margin 0.01, confidence 95%, p = 0.5, infinite population)
$ hfim sampling plan --margin 0.01 --confidence 0.99 --population 1000000
n = 16317  (margin 0.01, confidence 99%, p = 0.5, finite population N=1000000)
```

### A campaign that stopped on the margin

A register campaign (`x10` to `x15`, 64 bits) with this block:

```yaml
num_injections: 2000
sampling:
  margin: 0.05
  outcome: masked
  min_injections: 100
  batch: 50
```

The half-width of `masked` fell below 0.05 at the checkpoint of 400. The workers had started 22 injections past 400; they were discarded. The STATISTICAL SAMPLING section of its `results.txt`:

```text
STATISTICAL SAMPLING
============================================================
Rule: masked within +/-0.05 at 95% (wilson), checkpoints from 100 every 50, cap 2000
Stopped at 400: margin_reached (binding outcome masked, 22 runs past the stop discarded)
Valid injections: 400 (+0 framework rows excluded)
Leveugle n for this margin at p=0.5: 385

outcome       p-hat    lower    upper      +/-
sdc         0.00000  0.00000  0.00951  0.00476  (rule of three: <= 0.00749)
crash       0.00000  0.00000  0.00951  0.00476  (rule of three: <= 0.00749)
timeout     0.40750  0.36045  0.45631  0.04793
detected    0.00000  0.00000  0.00951  0.00476  (rule of three: <= 0.00749)
masked      0.59250  0.54369  0.63955  0.04793
failure     0.40750  0.36045  0.45631  0.04793

Zones:
  registers: x10, x11, x12, x13, x14, x15; sites=6, faults/site=64, population=340608
  instants: icount: instruction count uniform in [275, 1161]
Note: one zone: strata has nothing to weight; the estimate is the simple random sample's
```

The same campaign without `sampling:` and with `num_injections: 400` produced the same 400 faults and the same 400 outcomes.

Its `sampling.json`, trimmed (the full file has every checkpoint and every outcome; every field is described in [Output files](../reference/output-files.md#samplingjson)):

```json
{
  "rule": {"margin": 0.05, "confidence": 0.95, "outcome": "masked", "min_injections": 100,
           "batch": 50, "strata": "by_size", "interval": "wilson"},
  "cap": 2000,
  "stop_index": 400,
  "stop_reason": "margin_reached",
  "binding_outcome": "masked",
  "discarded_past_stop": 22,
  "history": [
    {"checkpoint": 100, "binding": "masked", "half_width": 0.09587165683803833, "valid": 100},
    {"checkpoint": 350, "binding": "masked", "half_width": 0.051115291876740465, "valid": 350},
    {"checkpoint": 400, "binding": "masked", "half_width": 0.047931807984955443, "valid": 400}
  ],
  "valid": 400,
  "counts": {"masked": 237, "timeout": 163, "sdc": 0, "crash": 0, "detected": 0},
  "estimates": {
    "masked": {"estimate": 0.5925, "lower": 0.5436883047891221, "upper": 0.639551920759033,
               "half_width": 0.047931807984955443, "method": "wilson", "n": 400, "successes": 237}
  },
  "population": {
    "zones": {"registers": {"sites": 6, "bits_per_site": 64, "faults_per_site": 64,
                            "space": 384, "population": 340608}},
    "instants": {"count": 887, "how": "icount: instruction count uniform in [275, 1161]"}
  }
}
```

### Combining two zones

A second campaign on the same binary, golden run and window targeted 512 bytes of `.bss` and stopped at its first checkpoint, 100, with every injection `masked`. Combined with the register campaign:

```console
$ hfim sampling combine results/sfi-sampled-masked-20261209 results/sfi-bss-20261209 \
      --outcome masked --allocate neyman --margin 0.03
masked weighted by zone size: 0.96507 [0.94511, 0.97794] (+/-0.01642, wilson, n_eff 500)
masked weighted by injections (not a population estimate): 0.67400
  registers: 237/400, size 384 (weight 0.0857)
  memory: 100/100, size 4096 (weight 0.9143)
neyman allocation for +/-0.03: 8 injections
  registers: 8
  memory: 0
```

The `.bss` zone is about eleven times larger in bits than the registers, so the size-weighted rate, 0.965, is close to the `.bss` rate. Pooling the 500 rows as one sample would give 0.674, because the registers received four times as many injections as `.bss`. The Neyman allocation gives 0 to `.bss` because its pilot has no variance: 100 of 100 masked. A pilot with no failure in a zone says little about that zone's rate, so give each zone at least `min_injections` before trusting the allocation.

## Decision matrix

Every option that can meet `sampling:` has one of three decisions:

- **Supported**: it runs with the meaning given.
- **Refused**: the campaign does not load. The message says why and what to use instead.
- **Warned**: the campaign runs. The warning says what the estimate then means.

| Id | Option | Decision | Meaning |
|---|---|---|---|
| M1 | no `sampling:` block | supported | nothing changes |
| M2 | `num_injections` | supported | the cap; the last checkpoint |
| M3 | cap below the Leveugle size at p = 0.5 | warned | the campaign may end with `cap_reached` |
| M4 | `min_injections` above the cap | refused | lower `min_injections` or raise the cap |
| M5 | malformed block, unknown key, out-of-range value, `interval: wald` | refused | Wald is not offered: its coverage fails near 0 and 1 (Brown, Cai and DasGupta) |
| M6 | `strata: neyman` | refused | Neyman needs a pilot; use `hfim sampling combine --allocate neyman` |
| M7 | `outcome` a framework label (`unknown`, `error`, ...) | refused | those rows are not faults of the system |
| M8 | `outcome: detected` without `detection_string` | warned | only `fim_exit(1)` counts as detected; the rate may be 0, reported with the rule of three |
| M9 | `faultlist_csv` | refused | a given list is not a random draw; replay it without sampling |
| M10 | the cap | supported | only from `num_injections` (or a batch entry's `injections`); it cannot be a command option |
| M11 | Server | supported | the gateway runs a sampled campaign as one job instead of one job per injection, so the stop rule can apply |
| M12 | `--inject-index` (one injection) | warned | runs that one injection; there is no stop |
| M13 | batch entry with `sampling:` | supported | the entry's block replaces the defaults' block as a whole |
| M14 | `hfim sampling combine` | supported | refused when the binary, golden, fault model, backend, `multi_bit_count` or window differ |
| M15 | register target | supported | zone = registers x width; with `auto_registers` the registers found in the ELF (and with `include_floats` its FP registers) |
| M16 | memory target (section, range, `target_variable`) | supported | zone = aligned words x width |
| M17 | `.stack-live` | supported; warned in breakpoint mode | `icount` and `timer`: the size is the golden run's stack pointer envelope; it shares the golden run of the other zones, so it combines with them. Breakpoint mode: each fault lands in the stack that is live when it fires, so the zone has no single size; it is reported without one and cannot be weighted by size |
| M18 | `memory_random_fallback` | warned | gem5 draws the address; the zone has no size |
| M19 | cache data, `cache_lines: all` | supported | zone = sets x ways x line bytes |
| M20 | cache data, `cache_lines: valid` (the default) | warned | a conditioned population: faults that hit a line holding data |
| M21 | `cache_set` or `cache_way` fixed | warned | the estimate is for that slot only |
| M22 | `cache_level_sweep` | supported with `cache_lines: all`; refused with `valid` and `by_size`; warned with `strata: none` | `valid` lines have no fixed size to weight by |
| M23 | targets whose site gem5 chooses (`cache_tag`, `tlb`, `rob`, `ruby_*`, `nvm_tags`, ...) | refused | the sites are not independent random draws |
| M24 | DRAM | supported | |
| M25 | `ecc_parity_*` | supported | sized as the cache level it protects |
| M26 | cache target on `gem5-ruby` | refused | Ruby caches are reached through the Ruby targets |
| M27 | CSR target | refused | CSR faults come only from `faultlist_csv` |
| M28 | OVP backend | refused | its replay loop runs a fixed list |
| M28b | RTL backend | refused | the adaptive stop is not on RTL yet. Its draw is seeded and uniform over bits and cycles, so a campaign of fixed `num_injections` is a simple random sample: `results.txt` prints, under STATISTICAL SAMPLING, each outcome's Wilson interval at 95% (rule of three for an outcome with no event), and when the draw pruned targets, the bits chosen, the bits drawn from and each rate rescaled to every chosen bit ([RTL backend](../backends/rtl-reference.md#results)) |
| M29 | single-bit flip, stuck-at-0, stuck-at-1 | supported | |
| M30 | `multi_bit_count` | supported | a site holds C(bits, k) faults |
| M31 | `bit_width` | supported | bits per site |
| M32 | `injection_mode: icount`, `timer` | supported | instants = the injection window |
| M32 | `injection_mode: breakpoint` | warned | with the golden run's hit counts, an executed instruction of the window is drawn uniformly (a PC by its hit count, then one of its hits); a fixed PC or an executed `fim_breakpoint` marker limits the draw to that PC's hits; without hit counts, a 2-byte aligned address of the window is drawn, which is not a draw over executed instructions. `population.instants` names the draw that ran |
| M33 | `injection_icounts` | refused | a fixed list of instants is not a random draw |
| M34 | `inject_at_addr`, `inject_at_symbol`, `inject_at_instruction` | warned | one fixed instant, or in breakpoint mode one fixed PC drawn among its golden executions: the estimate holds for that instant or instruction only |
| M35 | `injection_pc_exclude` | supported | in breakpoint mode the excluded PCs and their executions leave the population; in other modes it has no effect |
| M36 | multicore | supported; warned on QEMU breakpoint SMP | every hart's copy of the target is a site; QEMU SMP runs are not bit-exact |
| M37 | `num_workers` | supported | the stop index does not depend on it |
| M38 | `serial_pty` feeder | supported | |
| M39 | gem5, sequential or parallel | supported | runs in windows that end on the checkpoints |
| M40 | hardware backend | supported | same loop as gem5 |
| M41 | `injection_timeout`, hang detection | supported | a timeout is an outcome; a slow injection holds the decision until it finishes |
| M42 | `continue_on_error` | supported | error rows leave the denominator |
| M43 | interrupt (Ctrl-C) | supported | closes on the prefix with stop reason `interrupted` |
| M44 | rerun with the same seed | supported | draws the same list and stops at the same index; there is no resume |
| M45 | golden reuse | supported | `sampling` does not enter the golden or checkpoint keys |
| M46 | `sampling_with_replacement: true` | supported | Leveugle's size without the finite-population correction |
| M46 | `sampling_with_replacement: false` | supported | the finite-population correction applies to each zone whose draws are uniform over a known number of faults (bits x instants); see [Finite-population correction](#finite-population-correction) |
| M47 | one zone with `strata: by_size` | supported | the estimate is the simple random sample's |
| M48 | `hooks` | supported | |
| M49 | `checkpoint` | supported | |
| M50 | `results` options | supported | |

## Sources

- R. Leveugle, A. Calvez, P. Maistri, P. Vanhauwaert, "Statistical fault injection: Quantified error and confidence", DATE 2009, pp. 502-506, doi:10.1109/DATE.2009.5090716. Sample size with the finite-population correction.
- W. G. Cochran, *Sampling Techniques*, 3rd ed., Wiley, 1977. Proportions, stratified estimation, proportional and Neyman allocation.
- E. B. Wilson, "Probable inference, the law of succession, and statistical inference", JASA 22 (1927) 209-212.
- C. J. Clopper, E. S. Pearson, "The use of confidence or fiducial limits illustrated in the case of the binomial", Biometrika 26 (1934) 404-413.
- L. D. Brown, T. T. Cai, A. DasGupta, "Interval estimation for a binomial proportion", Statistical Science 16(2) (2001) 101-133.
- R. G. Newcombe, "Two-sided confidence intervals for the single proportion: comparison of seven methods", Statistics in Medicine 17 (1998) 857-872. Test values.
- J. A. Hanley, A. Lippman-Hand, "If nothing goes wrong, is everything all right?", JAMA 249 (1983) 1743-1745. Rule of three.
- E. L. Korn, B. I. Graubard, Survey Methodology 24(2) (1998) 193-201. Interval of a stratified estimate.
- Y. S. Chow, H. Robbins, Ann. Math. Statist. 36 (1965) 457-462. Fixed-width sequential intervals.
- I. Tuzov, D. de Andres, J.-C. Ruiz, "Accurate robustness assessment of HDL models through iterative statistical fault injection", EDCC 2018.
- A. Ruospo et al., "Assessing convolutional neural networks reliability through statistical fault injections", DATE 2023. Data-aware sizing.
- A. Ruospo, M. Sonza Reorda, R. Mariani, E. Sanchez, IEEE Transactions on Computers 74(7) (2025) 2431-2444, doi:10.1109/TC.2025.3566863. Iterative statistical fault injection.

## Where HFIM departs from the sources

- **Sizing and stopping use different intervals.** Leveugle's size comes from the normal (Wald) interval. It is used for planning only. The stop and the report use Wilson or Clopper-Pearson, whose coverage holds near 0 and 1, where SDC rates are.
- **Exact quantile.** HFIM uses the exact normal quantile and rounds up. At 99% that gives 16588 where the paper, with t = 2.5758, gives 16587.
- **Half-width.** The stop compares (upper - lower) / 2 with the margin. Wilson and Clopper-Pearson intervals are not symmetric around p.
- **Checkpoints.** The sequential rule looks only at fixed checkpoints, not after every injection. The tests measure the coverage of the stopped interval by simulation (at least 0.93 at a nominal 0.95 for margin 0.02).
- **Stratified variance.** Cochran's unbiased estimator with n_h - 1; the interval of the total uses the effective sample size (Korn and Graubard). The weight W_h comes from the zone's size in bits and the correction f_h = n_h / N_h from its design population, which Cochran writes as the same N_h because his strata are weighted by their population.
- **Neyman allocation** runs only across completed campaigns (`hfim sampling combine`), which serve as the pilot. A single campaign cannot allocate by an unknown variance.
- **Breakpoint mode** draws a PC weighted by its golden hit count, then a hit of it, which is uniform over the executed instructions of the window. A fixed PC, an executed `fim_breakpoint` marker or a golden run without hit counts changes the draw; the report names it.
- **Queue dispatch.** With `sampling:`, parallel workers take injections one at a time from a shared queue so the prefix fills in order. Without it, the static split across workers is unchanged.
