# RTL changelog

What changed on the RTL backend in each hfim release, newest first, with the hfim-sim-rtl release each one needs. What the backend does today is in the [RTL backend](rtl.md) guide and the [RTL backend reference](rtl-reference.md).

## hfim 1.27.0

Works with the hfim-sim-rtl releases that hfim 1.26.0 works with.

- **A `fim_exit` code other than 0 and 1 is `crash`.** A fault can make the program end with a code of its own, for example `fim_exit(16)`. Up to hfim 1.26.0 the RTL backend (OVP and hardware too) gave such a run the outcome of its observables, usually `masked`; it is now `crash`, as on QEMU and gem5 and as [Fault classification](../manual/fault-classification.md#how-crash-is-decided) says. The row keeps its `exit_code`, and its `masked_state` is empty, as in every row that is not `masked`. Fix an older `injections.csv` by reading `exit_code`: a `masked` or `sdc` row with a code other than 0 and 1 is a crash. In the 200-row references this is one row for `sum` (seed 42, `injection_id` 74, code 16: 173 masked and 12 crashes, not 174 and 11) and one for openC906 `mmult` on `cache_l1i` with `cache_lines: valid` (`injection_id` 153, code 656: 164 masked and 14 crashes, not 165 and 13).
- A run that exits with code 0 while a pending store leaves the result incomplete is now `infrastructure_failure`. Timeouts, crashes and detections keep their outcome.
- `RTL_MEASUREMENT_VERSION` stays 8: a golden run that ends with a code other than 0 was always refused, so no golden changes, and the draw is the same.

## hfim 1.26.0 (hfim-sim-rtl 0.9.0)

hfim-sim-rtl 0.9.0 requires hfim 1.26.0 or later; its PicoRV32 and openC906 records are 0.8.0's, byte for byte, and so are the rows of every single-core campaign.

- **rocket4, four Rocket cores, chosen by the board.** The manifest's `machines.hfim-rtl-rocket4` entry; `num_cores` must be the design's cores, `target_core` chooses the core and is drawn after the register, the bit and the cycle, so a single-core draw is unchanged. Register faults (x1 to x31) only, bit flips only ([Several cores](rtl-reference.md#several-cores-rocket4)).
- **`injection_mode: breakpoint` with `inject_at_symbol` on rocket4.** The golden records every arrival of a core at the symbol; FaultlistBuilder draws the arrival and the core as for QEMU and the hardware, and the fault is written at the arrival's cycle. `arrival_core`, `harts_at_pc` and `inject_symbol` in `injections.csv`; a breakpoint row of `faultlist_csv` is never redrawn and may name its point by symbol.
- **`target_core: arriving`** (QEMU and RTL, breakpoint only): the fault goes to the hart that arrived. On QEMU, with several harts at the point and GDB not stopped on one of them (always after the plugin's pause), the hart is drawn from the campaign's `seed` and the `injection_id`, apart from every other draw; a replay under MTTCG can find other harts there and draw another ([Multicore](../manual/multicore.md)).
- `RTL_MEASUREMENT_VERSION` 8: the golden of a design of several cores records its cores, arrivals, observed proof and CPU-to-hart map; the point of a breakpoint campaign is in the golden's key. A single-core golden records what it did and is measured again once.
- An RTL golden's wall cap is the campaign's numeric `timeout`, else 7,200 s (`hfim run` gave it 60 s).
- `faultlist_qemu.csv` is not written for a design of several cores, which counts instructions per core.
- **On QEMU, hardware and OVP too: a replayed `breakpoint` row is pinned.** A row of `faultlist_csv` whose `hit_instance` the golden does not reach is refused at load, and a hit the run does not reach is an `infrastructure_failure`; up to hfim 1.25 a QEMU replay drew another point after a miss (a drawn campaign still does). On the hardware backend the golden's hits are capped at `hardware.debug.max_pc_hits`, so a row drawn under a larger cap is refused ([Replaying exact faults](../manual/running-campaigns.md#replaying-exact-faults)).
- **Arrival columns only where they are asked for.** `arrival_core`, `harts_at_pc` and `inject_symbol` (in `injections.csv`, `report.tsv` and `faultlist.json`) are written only by a campaign with `target_core: arriving`, on a design of several cores on RTL, or replaying a `faultlist_csv` that names its points by `inject_symbol`; every other campaign writes the files of hfim 1.25.x.
- An RTL breakpoint replay of an `injections.csv` refuses a row whose `cycle` or `arrival_core` is not the golden's arrival `hit_instance` (another golden: a rebuilt ELF or package).

## hfim 1.25.2

Runs the same packages as hfim 1.25.0 (hfim-sim-rtl 0.8.0 for openC906's D-cache).

- **`timeout: auto` covers a hang.** On openC906 a hang runs to the cycle budget (`hang_icount_factor`, 10x the golden's cycles). From hfim 1.25.2 `timeout: auto` on RTL covers that budget: `timeout_factor` (1.5) x `hang_icount_factor` x 2 x the golden's wall time, at least 30 s (219 s for `mmult`; the 2 is a margin for a loaded host, since the golden runs alone and the rows `num_workers` at a time). Up to hfim 1.25.1 it was 1.5x the golden's wall time, 30 s for `mmult`, and every hang ended as `infrastructure_failure`, out of the rates. ([openC906](rtl-reference.md#openc906))
- **The rates over every chosen bit in the table.** From hfim 1.25.2 the OUTCOME DISTRIBUTION table says it too: its title names the population (`drawn subset: 1152 of 1984 bits`), each Percentage is over the drawn subset, and the All bits column beside it is the rate over every chosen bit with its interval, with a FAILURE row; `report.html` and `report.tsv` give the same, and `metadata.json` adds `statistics_rescaled` (its `statistics` are unchanged). Without pruning, and on every other backend, these files are as before. ([Results](rtl-reference.md#results))
- **`cache_lines: valid` draws each (valid line, cycle) pair alike.** hfim 1.25.1 drew the cycle uniform and then a line valid at it, which gave the cycles with few valid lines more weight. The rows of a `valid` campaign change for the same seed (openC906 `mmult`: `cache_l1d` 57 masked and 143 SDC against 55 and 145; `cache_l1i` 171, 10, 10, 9 against 165, 11, 13, 11); `rtl_targets.json` says `valid_draw: line_cycle`. `cache_lines: all`, a replayed faultlist, a stuck-at and every other family give the same rows. `RTL_MEASUREMENT_VERSION` 7, so every RTL golden of 1.25.1 is measured again. gem5's draw is unchanged. ([Caches](rtl-reference.md#caches))
- A Server schedules RTL as Injection Jobs, as before, now because `JOB_GRANULARITY` says so (hfim-server 1.7.16 reads it). Measured (native, 200 faults, four workers): openC906 `mmult` 363 s as Injection Jobs against 1,161 s as one Campaign Job, PicoRV32 `sum` 52.1 s against 4.0 s; the long campaigns decide.
- The templates' flip-flop campaigns are `flop.yaml` (was `register.yaml`; `gpr.yaml` is unchanged), openC906 template 0.6.0 and PicoRV32 template 0.6.0, which pins hfim-sim-rtl 0.8.0 (its rows equal 0.6.0's).

## hfim 1.25.0 (hfim-sim-rtl 0.8.0)

- hfim 1.25.0 reads openC906's D-cache with hfim-sim-rtl 0.8.0: the golden's MHCR, the result read through the D-cache and `cache_l1d` with `cache_lines: valid` ([Caches](rtl-reference.md#caches)); with 0.7.0 it runs what keeps the D-cache off as hfim 1.24.0 does, and refuses `cache_l1d` with `cache_lines: valid` and a golden that turns the D-cache on.
- `RTL_MEASUREMENT_VERSION` 6 (hfim 1.25.0): the D-cache's layout and the MHCR, so a golden of 1.24 is measured again.
- hfim-sim-rtl 0.8.0 maps the exit device and the UART strongly ordered and not cacheable (a patch of the C906's system map), which changes openC906's cycles with the D-cache off too (`sum`: 1,699 instead of 1,702).
- With hfim-sim-rtl 0.8.0 the crash message of the template's program names the first bus error at 0x1f4; before hfim-sim-rtl 0.8.0, which filled the line, it was 0x1f0.
- **The openC906 template 0.5.0** goes with hfim-sim-rtl 0.8.0: its startup sets the caches as a real C906 boot does (MCOR `0x30013`, MHCR `0x7F`, MHINT `0x610C`). The template's startup turns the D-cache on (MHCR `0x7F` and MHINT `0x610C`, template 0.5.0; 0.4.x wrote `0x71`, the D-cache off). Template 0.4.x kept the D-cache off (MHCR `0x71`).

## hfim 1.24.0 (hfim-sim-rtl 0.7.0)

- hfim 1.24.0 adds `cache_l1i` and `cache_l1d` on openC906 ([Caches](rtl-reference.md#caches)), with hfim-sim-rtl 0.7.0, which lists openC906's memories as targets and traces the golden's cache lines; it runs 0.6.0 as hfim 1.23.0 does.
- The cache families need a package whose manifest says `archs.riscv64.cache_trace: true`, hfim-sim-rtl 0.7.0.
- `RTL_MEASUREMENT_VERSION` 5: a golden of hfim 1.23 has no line trace and is measured again.
- Before hfim-sim-rtl 0.7.0 the cache, BHT and JTLB arrays were no targets (only a build with `HFIM_RTL_C906_MEMORIES=1` added them, one target per word, 71 MB of list). With 0.7.0 openC906's 544 memories are targets, and `target_elements: [all]` stays the flip-flops alone, as before 0.7.0.

## hfim 1.23.0 (hfim-sim-rtl 0.6.0)

- hfim 1.23.0 has three fault families (`flop`, `register`, `memory`; [Fault families](rtl-reference.md#fault-families)); `fault: memory` needs hfim-sim-rtl 0.6.0, and `fault: register` on PicoRV32 too (its `cpuregs[N]` tagged `xN`).
- `fault: memory` needs a package whose manifest says `memory_faults: true`, hfim-sim-rtl 0.6.0 ([Memory](rtl-reference.md#memory)).
- Up to hfim 1.22, an RTL campaign was `target_types: [register]` with `target_registers` naming state elements, and its rows had `target_type` `register`. Such a campaign is `fault: flop` with the same list in `target_elements`; its draw is the same fault for fault (the reference campaigns of `sum` and `mmult` give the same rows but the `target_type` column, [Results](rtl-reference.md#results)), and a faultlist of such rows replays with `target_type` `flop`.
- The families of hfim 1.23.0 change no fault of an existing campaign (hfim-sim-rtl 0.5.0, native form): `sum` with `fault: flop`, `target_elements: [all]` gives the rows of hfim 1.22.0 on 200 (seed 42, default draw and `include_pruned_targets: true`) and 1000 rows, and `mmult` (`flop.yaml`) on 200 rows, every column equal but `target_type`, `flop` where it was `register`. `mmult` with `fault: register` on x1..x31 (`gpr.yaml`, seed 7) gives the 200 rows of hfim 1.22.0 with `target_name` `xN` in place of the flip-flop that holds it, every other column equal, and the same `faultlist_qemu.csv`.

## hfim 1.22.0

- hfim 1.22.0 runs the same packages and adds the `cycle`, `instret` and `masked_state` columns, `faultlist_qemu.csv`, the intervals of `results.txt` and the stuck-at draw from the window's start ([Fault models](rtl-reference.md#fault-models)).
- A stuck-at is a defect there from the start: from hfim 1.22.0 its seeded draw picks only the bit, and every fault starts at the window's first cycle (`RTL_MEASUREMENT_VERSION` 3; hfim 1.21 drew its cycle as a flip's).

## hfim 1.21.0 (hfim-sim-rtl 0.4.0)

- hfim 1.21.0 runs hfim-sim-rtl 0.4.0 from the golden's checkpoints ([Checkpoints and early stop](rtl-reference.md#checkpoints-and-early-stop)), and runs 0.3.0 and 0.2.0 as hfim 1.20.0 does.
- With hfim-sim-rtl 0.4.0 (its manifest says `checkpoints: true`) the golden run also takes checkpoints of its whole state, each row starts from the golden's last checkpoint before the fault instead of from reset, and a bit flip stops early when the whole state is the golden's again.
- `rtl_checkpoints: false` runs every row from reset to the end, as hfim 1.20.0.
- hfim-sim-rtl 0.4.0 adds openC906: with hfim 1.21.0, `arch: riscv64` runs openC906 ([openC906](rtl-reference.md#openc906)).
- hfim 1.20.0 and 1.19.3 run 0.4.0's PicoRV32 as they run 0.3.0, every row from reset; openC906 needs hfim 1.21.0.

## hfim 1.20.0 (hfim-sim-rtl 0.3.0)

- hfim 1.20.0 runs hfim-sim-rtl 0.3.0 with one testbench per worker and pruned targets, and still runs 0.2.0, one testbench per injection; hfim 1.19.3 runs 0.3.0 one testbench per injection, without pruning.
- From hfim-sim-rtl 0.3.0 (its manifest says `batch: true`) HFIM keeps one testbench per worker for the whole campaign and sends it one fault after another on its standard input. With 0.2.0 every injection is a testbench of its own.
- With 0.2.0 an injection took about 0.37 s in the docker form, where starting and removing a container for each injection takes nearly all of it, and about 0.035 s in the native form (`sum`, 200 injections, one worker, local).
- Pruning changes what a campaign measures (the masked share drops), so an RTL campaign or golden of hfim 1.19.x is not reused (`RTL_MEASUREMENT_VERSION` 2). ([Pruned targets](rtl-reference.md#pruned-targets))
- With `include_pruned_targets: true` the draw is the one of hfim 1.19.3 and hfim-sim-rtl 0.2.0, fault for fault.

## hfim 1.19.3 (hfim-sim-rtl 0.2.0)

hfim 1.19.3 runs every RTL row from reset, one testbench per injection, without pruning; it runs 0.3.0 and 0.4.0's PicoRV32 the same way (above).

See also: [RTL backend](rtl.md) · [RTL backend reference](rtl-reference.md)
