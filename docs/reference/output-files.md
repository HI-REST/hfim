# Output files

Every campaign writes one directory, `<output_dir>/<campaign_id>/`. `output_dir` defaults to `results`. The campaign ID is the benchmark name and the start time: `fibonacci_20260916_124622_491942`.

## Directory layout

```text
results/fibonacci_20260916_124622_491942/
├── injections.csv          one row per injection
├── faultlist.json          what each injection was asked to do
├── metadata.json           campaign identity and outcome counts
├── provenance.json         inputs, tool versions and hashes
├── report.tsv              tab-separated summary, one line per injection
├── results.txt             human-readable summary
├── sampling.json           only with a sampling: block
├── report.html             written by `hfim report`
├── marker_readback.csv     only with record_at_injection
├── infra_diagnostics/      only when a run never reached its injection point
│   └── injection_0076.txt
├── source/                 only on a Server: benchmark sources and the injected ELF
└── injections/
    ├── 0001/
    │   ├── output.txt
    │   └── state.json
    └── 0002/
```

| File | Written | Contents |
|---|---|---|
| `injections.csv` | always | one row per injection: target, bit, values, outcome. See [injections.csv](#injectionscsv) |
| `faultlist.json` | always, before the first injection | the drawn faults. See [faultlist.json](#faultlistjson) |
| `metadata.json` | always | campaign ID, benchmark, seed, fault model, outcome counts. See [metadata.json](#metadatajson) |
| `provenance.json` | always | hashes of every input, tool versions, parameters. See [provenance.json](#provenancejson) |
| `report.tsv` | always | the main columns of `injections.csv`, tab-separated. See [report.tsv](#reporttsv) |
| `results.txt` | always | outcome table, per-register and per-hart breakdown, error margin. See [results.txt](#resultstxt) |
| `sampling.json` | campaigns with a `sampling:` block | the stop rule, where and why the campaign stopped, each outcome's rate with its interval, the size of each zone, the campaign identity. See [sampling.json](#samplingjson) |
| `report.html` | by `hfim report [campaign_id]` | HTML report with charts. Cards and chart show every outcome of the system under test that occurred, as a share of the valid rows; `unknown` and `infrastructure_failure` are counted in a line below the cards |
| `marker_readback.csv` | on QEMU when recording is enabled for a variable or group | the value of each observable at the injection point, before the fault. See [marker_readback.csv](#marker_readbackcsv) |
| `infra_diagnostics/injection_NNNN.txt` | when a run timed out waiting for its injection point | whether it reached `fim_init`, the PC and registers of every hart, the end of the consoles |
| `source/` | Server campaigns (`hfim run --on`), when the job that records the last row merges the rows; a local `hfim run` does not write it, with any `num_workers` | the benchmark's `.c`, `.h`, `.S`, `.rs`, `.py`, `Makefile`, `Cargo.toml` and `fim.yaml`, and the ELF under `source/build/` |
| `injections/NNNN/` | with `results.save_per_injection: true` (default) | per-injection files, see [Per-injection files](#per-injection-files) |
| `faultlist.csv` | RTL, a seeded draw | the drawn faults as a fault list that `faultlist_csv` replays |
| `rtl_targets.json` | RTL, a seeded draw | the package's target list and its SHA-256, the chosen targets and their bits, what was pruned and why, the bits drawn from and the window of cycles; with `cache_lines: valid` each row's line. See [RTL backend](../backends/rtl-reference.md#results) |
| `faultlist_qemu.csv` | RTL, when a row has `instret` (openC906) | the rows on x1 to x31 and in memory, placed by `instret`, for a backend that counts instructions. See [RTL backend](../backends/rtl-reference.md#results) |
| `rtl_evidence/injection_NNNN.json` | RTL, every injection | what was requested and what the testbench reported. See [RTL: rtl_evidence/](#rtl-rtl_evidence) |

The `results:` block of the campaign controls the per-injection files:

| Key | Default | Effect |
|---|---|---|
| `results.save_per_injection` | `true` | a directory per injection |
| `results.save_uart_output` | `true` | `output.txt` |
| `results.save_register_dump` | `false` | `registers.json` |
| `results.save_observable_state` | `true` | `state.json` for `sdc` injections |
| `results.cleanup_injections` | `false` | delete `injections/` after `injections.csv` and `report.tsv` are written |

These keys are read only under `results:`. Any other key in the block, except an annotation starting with `x_`, and any of them at the top level of the campaign file, is refused before the campaign starts.

## injections.csv

One row per injection, sorted by `injection_id`. The header is the union of every backend's columns. A column outside the always-present set is dropped when it is empty in every row, so a QEMU register campaign has no cache or power columns.

### Core columns

| Column | Filled by | Meaning |
|---|---|---|
| `injection_id` | all | 1-based index; equals the faultlist `index` plus 1 |
| `timestamp` | all | ISO 8601 time the row was recorded |
| `instruction_count` | all | `icount` mode: the instruction the fault is placed by, counted from reset; QEMU writes the fault just after it has run, OVP just before ([Replaying on another backend](../manual/running-campaigns.md#replaying-on-another-backend)). `breakpoint` mode: the drawn program counter, in decimal. gem5: committed-instruction count. RTL: the clock cycle (as `cycle`), so a replay and older readers find it here; in `breakpoint` mode (rocket4) the point's address, as on QEMU, and `cycle` the arrival's cycle |
| `cycle` | RTL | the clock cycle from the release of reset at which the fault was written |
| `instret` | RTL (openC906) | the instructions the core retired from the first one of `fim_init` to the fault: the same point of the program on a backend that counts instructions (`faultlist_qemu.csv`). Empty on PicoRV32 |
| `target_type` | all | `register`, `memory`, a gem5 target such as `cache`, `dram`, `phys_reg`, or on RTL `flop`, `cache_l1i`, `cache_l1d` |
| `target_name` | all | register name (`x14`, `fa0`), byte address (`0x80000210`), gem5 structure (`cache_l1d`), or on RTL a state element (`reg_pc`) or a word of a cache memory (`<memory>[<index>]`) |
| `original_value` | all | value read before the fault, hex |
| `faulty_value` | all | value written after the fault, hex |
| `bit_position` | all | the bit that was flipped or forced; the first one for a multi-bit fault |
| `hit_instance` | all | `breakpoint` mode: which execution of the drawn address the fault fired on, 0 = first. `0` in other modes |
| `actual_pc` | QEMU | address where execution stopped. QEMU honours a pending stop only at the end of a translation block, so in a tight loop it can differ from the requested point. Empty for a backend that reports no stop address |
| `outcome` | classifier | `masked`, `sdc`, `detected`, `crash`, `timeout`, or one of the [other outcomes](#other-outcome-values) |
| `execution_time` | all | wall-clock seconds of the run |
| `exit_code` | all | reported exit status. On gem5 a verified guest exit supplies its return value. A gem5 process failure records the simulator's process status. Some backends leave this column empty on a timeout or crash pattern |
| `timed_out` | all | `True` when the run was stopped by a time or instruction limit |
| `hang_cutoff` | QEMU, gem5, OVP, RTL | `True` when the backend confirms the instruction limit (`hang_icount_factor`) stopped the run, `False` otherwise. On RTL the limit is the cycle budget |
| `stop_path` | QEMU | `pc_hit_counted` when the plugin counted the hits to a few before the drawn one, gdb the rest, and the plugin's record certified the stop (K hits inside the window, none past it, PC on the target); `pc_hit_at_k` when that stop was refused or missed and the same fault ran again with the plugin firing on K itself; `gdb_ignore_count` when the plugin refused the PC-hit stop and the same fault reached its hit on gdb's count of the hits; empty (and the column pruned) otherwise |
| `sdc_details` | classifier | for `sdc`: which observable differed, for example `result[6]: expected 8, got 24` |
| `state_match` | classifier | `True` when the observables equal the golden run, `False` when not, empty when no state was compared |
| `masked_state` | RTL (hfim-sim-rtl 0.5.0) | for a `masked` row: `state_equal` when the model's whole state at the end of the run is the golden's, `latent` when some state still differs; empty otherwise. The outcome is the same either way |

`hit_instance`, `actual_pc` and `hang_cutoff` are outside the always-kept set but carry a value in every QEMU row, so they appear in every QEMU campaign.

On gem5, a timeout sets `hang_cutoff` only when the simulator reports
`max_insts` and exactly one committed-instruction total equal to the
positive budget. HFIM also recognizes gem5's original wording for the
instruction limit. HFIM reads only lines that begin with a record's
marker, both for this flag and for how the run ended. A marker quoted
inside another line is ignored, so a wrapper message that quotes an
earlier run's `fim_exit` or `max_insts` neither ends nor times out the
run. The flag requires exactly one exit cause record. A repeated or
conflicting cause record leaves the flag false. A full-system script can
report `max_insts` for a stall before the budget is reached. The smaller
total keeps `hang_cutoff` false. A total above the budget also leaves the
flag false and the stop unconfirmed. Some CPU models can commit more than
one instruction in a cycle and pass the budget before they stop. Both
stops are `timeout` outcomes.

Simulator packages and forks should write these records to simulator
stdout. For a run stopped at a budget of 3,000 instructions, write

```text
FIM_EXIT_CAUSE: max_insts
FIM_TOTAL_INSTRUCTIONS: 3000
```

Start each record at the beginning of its line. Use the same counter and
starting point as `--max-insts`. Print the exact count in decimal without
padding. A missing, repeated or malformed total leaves the flag false.
Board diagnostics, guest output and rounded statistics do not supply the
count.

### Present when filled

| Column | Filled by | Meaning |
|---|---|---|
| `bit_positions` | all | `;`-separated bits of a multi-bit fault (`multi_bit_count` above 1) |
| `target_core` | QEMU, gem5, hardware, RTL | multicore: the hart whose registers took the fault, numbered within `target_cluster` |
| `target_cluster` | QEMU, gem5, hardware, RTL | multicore: the cluster of that hart |
| `target_pc` | QEMU | multicore register fault: where the targeted hart was when the fault landed; can differ from `actual_pc`, the hart that reached the injection point |
| `arrival_core` | QEMU, RTL | multicore `breakpoint` register fault of a campaign that opts in (`target_core: arriving`, a design of several cores on RTL, or a `faultlist_csv` with `inject_symbol`): the hart whose arrival at the point was the stop (QEMU: the thread GDB stopped on when it is at the point; else, and always after the plugin's pause, the only hart at the point, or with several there one drawn from `seed` and `injection_id`, which may not be the vCPU the plugin paused on, and a replay under MTTCG can find other harts there; RTL: the core of the golden's arrival `hit_instance`). It need not be `target_core` |
| `harts_at_pc` | QEMU, RTL | multicore `breakpoint` register fault of a campaign that opts in (as `arrival_core`): every hart of `target_cluster` at the point at that stop, `;` between them (RTL: the cores that arrive on that cycle) |
| `inject_symbol`, `inject_offset` | all | `breakpoint` mode with `inject_at_symbol` in a campaign that opts in (as `arrival_core`), or a `faultlist_csv` row given by symbol: the symbol (and offset) `instruction_count` was resolved from, so the row replays on another ELF with `instruction_count` blank |
| `error_message` | all | reason for `crash`, `infrastructure_failure` or `unknown` |
| `cache_level` | gem5 | `l1d`, `l1i` or `l2` |
| `set` | gem5 | set of the cache line gem5 hit |
| `way` | gem5 | way of the cache line gem5 hit |
| `block_offset` | gem5 | byte offset in that line; empty for a tag or coherence fault, which has none |
| `cache_ecc_corrected` | gem5 | `True` when the cache ECC model undid the fault |
| `cache_ecc_detected_bits` | gem5 | number of flipped bits the ECC model saw, in the data or, for an error it reported without correcting, in the check bits |
| `cache_ecc_engaged` | gem5 | `True` when the faulty line was read while the fault was present |
| `cache_evicted_unread` | gem5 | `True` when the faulty line was evicted without being read |
| `ecc_false_correct` | gem5 | ECC check-bit fault: `True` when the decoder flipped a clean data bit |
| `tag_fault_engaged` | gem5 | tag fault: `True` when a lookup used the corrupted tag |
| `dram_energy_J` | gem5, DRAMsim3 | DRAM energy, joules |
| `dram_writes_per_cell_max` | gem5, NVMain | highest write count of any cell |
| `endurance_failed` | gem5, NVMain | `True` when a cell exceeded its write endurance |
| `ecp_corrected_count` | gem5, NVMain | corrections made by the active NVMain fault model (ECP) |
| `total_power_W` | gem5, McPAT | total power, watts |
| `core_power_W`, `l1d_power_W`, `l2_power_W` | gem5, McPAT | power per block, watts |
| `total_area_mm2` | gem5, McPAT | area, mm² |
| `power_model` | gem5, McPAT | the power model, for example `mcpat_c906_inorder` |
| `power_model_note` | gem5, McPAT | known bias of that power model |
| `total_power_W_silicon_typ` | gem5, McPAT | datasheet typical power for comparison, watts |

### Other outcome values

| Value | Meaning | Counted in rates |
|---|---|---|
| `infrastructure_failure` | HFIM could not apply or verify the fault or establish a usable guest outcome. This includes [full-system gem5 process failures](../manual/fault-classification.md#how-gem5-reports-a-simulator-failure), even after a fault was applied | no |
| `unknown` | the run could not be classified | no |
| `stuck_after_wear` | NVMain: a cell exceeded its write endurance | yes |
| `latent_clean`, `latent_dirty` | gem5 cache ECC: the faulty line was evicted unread, clean or dirty | yes |
| `ecc_false_correct` | gem5 ECC check-bit fault: the decoder miscorrected a clean bit | yes |
| `tag_false_miss`, `tag_false_hit`, `tag_latent` | gem5 tag fault: a hit became a miss, a miss matched the wrong line, or the tag was never looked up | yes |

Percentages in `results.txt` and `metadata.json` are taken over the valid rows: all rows minus `infrastructure_failure` and `unknown`.

### Reading a row

A memory campaign on `fibonacci`, `icount` mode:

```text
injection_id,timestamp,instruction_count,target_type,target_name,original_value,faulty_value,bit_position,hit_instance,actual_pc,outcome,...
2,2026-09-16T12:46:43,942,memory,0x80000210,0x8,0x18,4,0,0x8000021e,sdc,...
```

| Column | Value | Reads as |
|---|---|---|
| `instruction_count` | `942` | the fault was applied after 942 retired instructions |
| `target_name` | `0x80000210` | one byte at this address, inside `result[]` |
| `original_value`, `faulty_value` | `0x8`, `0x18` | the byte held 8 and holds 24 after the flip |
| `bit_position` | `4` | `0x8 XOR (1 << 4) = 0x18` |
| `actual_pc` | `0x8000021e` | execution stopped at this instruction |
| `outcome` | `sdc` | the program ended with `fim_exit(0)` and its observables differ |
| `sdc_details` | `result[6]: expected 8, got 24` | element 6 of `result` carries the corruption |

A multicore campaign on PolarFire, `breakpoint` mode:

```text
injection_id,timestamp,instruction_count,target_type,target_name,original_value,faulty_value,bit_position,hit_instance,actual_pc,target_core,target_cluster,outcome,execution_time,exit_code,timed_out,hang_cutoff,sdc_details,state_match
1,2026-10-14T00:30:36.811049,2147509430,memory,0x80021098,0x10,0x4010,14,1963,0x800064b6,0,1,timeout,38.655,,True,False,,
```

`instruction_count` 2147509430 is `0x800064b6`, the drawn address, equal to `actual_pc`. The fault fired on execution 1964 of that address (`hit_instance` 1963, counted from 0). Bit 14 of the 8-byte word at `0x80021098` was flipped (`0x10` to `0x4010`). The run then exceeded the 30 s wall-clock limit (`timed_out` True, `hang_cutoff` False) and never called `fim_exit`, so `exit_code` and `state_match` are empty. `target_core` 0 in `target_cluster` 1 is U54_1. For a memory fault in shared memory this only names the first hart of the cluster; the fault itself lands in memory every hart reads.

## faultlist.json

Written before the first injection. It is a pure function of the seed, the ELF and the configuration, so the same inputs give the same file on any machine.

```json
{
  "campaign_id": "fibonacci_20260916_124622_491942",
  "benchmark": "fibonacci",
  "seed": 7,
  "num_injections": 20,
  "faults": [
    { "index": 0, "instruction_count": 607, "target_type": "memory",
      "target_name": "0x80000278", "bit_position": 1, "hit_instance": 0 }
  ]
}
```

| Field of `faults[]` | Meaning |
|---|---|
| `index` | 0-based; `injection_id` is `index + 1` |
| `instruction_count` | instruction count, or the address in `breakpoint` mode |
| `target_type`, `target_name`, `bit_position` | as in `injections.csv` |
| `hit_instance` | which execution of the address, 0 = first |
| `bit_positions` | multi-bit faults only |
| `target_core` | multicore only: the drawn hart |
| `inject_symbol`, `inject_offset` | `breakpoint` mode with `inject_at_symbol`, in a campaign that opts in (`target_core: arriving`, or a design of several cores on RTL): the symbol the address is |

With a `sampling:` block the campaign draws the whole cap and, when it stops, rewrites this file with the entries that ran: `faults` holds indices 0 to k - 1 and `num_injections` is k, the stop index. The entries after them are the ones the same seed draws, so they are not stored.

## metadata.json

| Field | Meaning |
|---|---|
| `campaign_id`, `benchmark`, `seed`, `num_injections`, `fault_model`, `target_types` | from the campaign |
| `config_path` | the campaign file |
| `num_workers` | injections run at once |
| `multi_bit_count` | bits per fault |
| `detection_string` | the console line that ends a run as `detected`, if set |
| `statistics` | `total`, `valid_total`, `dmr_effectiveness`, and `count` and `percentage` for every outcome; the same for a local and a server campaign |
| `completed_at` | end time |
| `target` | memory campaigns: the resolved address range and its size in bytes |
| `expected_injections`, `partial` | parallel and server campaigns: the planned count, and whether rows are missing |
| `sampling` | campaigns with a `sampling:` block: the same object as [sampling.json](#samplingjson). `num_injections` stays the cap; `statistics` counts the rows that ran |
| `statistics_rescaled` | RTL campaigns whose seeded draw pruned targets (hfim 1.25.2). Each outcome's rate over the bits drawn from and over every chosen bit; `statistics` is unchanged. See [statistics_rescaled](#statistics_rescaled) |

### statistics_rescaled

Written only for an RTL campaign whose draw pruned targets ([Pruned targets](../backends/rtl-reference.md#pruned-targets)); not for a replay of a fault list, a draw that pruned nothing or `cache_lines: valid`. The pruned faults are all masked, so a failure rate over every chosen bit is its rate over the bits drawn from times `scale`, and masked's is 1 - (1 - p) x `scale`. Rates are fractions, not percentages.

| Key | Meaning |
|---|---|
| `population` | `drawn subset`: the rates of `statistics` are over the bits drawn from |
| `bits`, `chosen_bits`, `pruned_bits` | the bits drawn from, the bits of the chosen targets, and the difference |
| `scale` | `bits` / `chosen_bits` |
| `valid`, `confidence`, `interval` | the valid rows, the confidence (0.95) and the interval, `wilson` |
| `outcomes` | one entry each for `masked`, `sdc`, `detected`, `crash`, `timeout` and `failure` (every outcome but masked) |
| `outcomes.<name>.count` | its rows |
| `outcomes.<name>.drawn` | `estimate`, `lower`, `upper`: the rate and its interval over the bits drawn from |
| `outcomes.<name>.rescaled` | `estimate`, `lower`, `upper`: the same over every chosen bit |
| `outcomes.<name>.rule_of_three` | only for an outcome with no row: `drawn` and `rescaled`, the rule-of-three upper bound over each |

## provenance.json

Binds the result to the exact inputs and tools that produced it. Two campaigns with the same `integrity.manifest_hash` had identical inputs, tools and parameters.

| Field | Contents |
|---|---|
| `schema_version` | `fim/provenance/v1` |
| `campaign_id` | the campaign ID |
| `inputs.benchmark` | `name`, `elf_path`, `elf_sha256`, `elf_size_bytes`, `section_hashes`, `entry_point`, `embedded_provenance` |
| `inputs.golden_run` | SHA-256 of the `trace.json`, `expected_output.txt`, `expected_output_streams.json` and `observable_state.json` of the golden run the campaign compared against, each when it exists |
| `inputs.config` | path and SHA-256 of the campaign file |
| `inputs.included_files` | every file of the campaign's include chain, in the order it was read: path and SHA-256 of the content the run used |
| `inputs.qemu_plugin` | `icount` mode: path and SHA-256 of the icount plugin |
| `toolchain.fim` | hfim `version`, `source_tree_sha256`, and git state |
| `toolchain.qemu`, `toolchain.gdb` | path, binary SHA-256, version string |
| `toolchain.qemu_resolved` | the simulator package used: `simulator`, `form`, `image`, `qemu_path`, `gdb_path`, `icount_plugin` |
| `toolchain.python` | version and interpreter |
| `parameters` | `seed`, `num_injections`, `fault_model`, `injection_mode`, `target_types`, `target_registers`, `bit_width`, `timeout`, and when set `campaign_name`, `description`, `memory_start`, `memory_end`, `board_spec`, `board_qemu_clock` |
| `environment` | `platform`, `arch`, `kernel`, `hostname_sha256` |
| `execution` | `started_at` (after the golden is bound, before it is loaded), `completed_at` (once the results are written), `injections_completed`, `injections_failed` |
| `outputs` | path and SHA-256 of `injections.csv`, `report.tsv`, `faultlist.json` |
| `artifacts` | the build, golden-run and campaign records the result was made from, with their keys, and `golden_dir`, the directory of that golden run |
| `campaign_machine` | server campaigns: `machine`, `core_identity`, `server_release`, `submission_id`, `snapshot_identity`, `transport` |
| `fleet` | parallel and server campaigns: `indices_with_provenance`, `reference_index`, `consistent`, `differing_indices`, and when every index has its times `started_at` (the first index's start), `completed_at` (the last index's end) and `longest_idle_s` (the longest time no index ran) |
| `integrity.manifest_hash` | SHA-256 over every field above |
| `snapshot_time`, `benchmark`, `elf`, `restore_hint` | added with `source/`: when it was taken and how to restore it |

`board_spec` and `board_qemu_clock` record the board description and the QEMU clock arguments it asked for. Both change what the guest does without appearing in the campaign file.

`fleet.consistent` is `false` when the per-injection provenance files disagree, for example after a rebuild or a new golden run during the campaign. `differing_indices` lists those injections.

## report.tsv

One line per injection, tab-separated, for `grep` and `awk`.

```text
index	target_type	target_name	instruction_count	bit_position	original_value	faulty_value	outcome	exit_code	execution_time	timed_out	state_match	error_message
```

Multicore campaigns append `target_core`, `target_cluster`, `target_pc`, and in `breakpoint` mode, when the campaign opts in (as for `arrival_core` in `injections.csv`), `arrival_core` and `harts_at_pc` after them. `index` is `injection_id`. `timed_out` is lowercase `true` or `false`. After the rows, lines starting with `#` give the total, the valid injections and the count and percentage of every outcome that occurred.

## results.txt

Sections, in order:

| Section | Contents |
|---|---|
| header | benchmark, architecture, fault model, injection mode, seed, total, duration, injection time, average time per injection. See [Duration](#duration) |
| `OUTCOME DISTRIBUTION` | count and percentage of every outcome that occurred, including the [target-specific ones](#other-outcome-values), `VALID` and `TOTAL`; `VALID` shows `n/a` instead of a percentage when no row is valid |
| DMR effectiveness | when the campaign has `detected` rows: `detected / (detected + sdc + crash)` |
| `PER-REGISTER BREAKDOWN` | outcome counts per `target_name`; when the campaign has target-specific outcomes, their sum is in the column `OTHER` (also in the per-hart table) |
| `PER-HART BREAKDOWN (target_core)` | multicore: outcome counts per hart, named as in `board.yaml` |
| `STATISTICAL CONFIDENCE` | sample size, error margin at 95 % and 99 %, injections needed for ±1 % |
| `PROVENANCE` | campaign ID, date, benchmark, the ELF the campaign resolved (also when a Build or the benchmark directory supplied it), seed, fault model, targets; what ran: the simulator package with its form and image, the QEMU binary with its machine and CPU (on the hardware backend, the probe), and the GDB; injection mode and timeout |
| `STATISTICAL SAMPLING (fixed n)` | RTL: each outcome's Wilson interval, the rule of three for an outcome with no event, the bits chosen and drawn from and the rates over every chosen bit when the draw pruned targets, masked rows by `masked_state`. See [RTL backend](../backends/rtl-reference.md#results) |
| `STATISTICAL SAMPLING` | campaigns with a `sampling:` block: the rule, the stop index and reason, the [valid rows](glossary.md) and the excluded ones, each outcome's rate and interval, the zones and their sizes, notes. See [sampling.json](#samplingjson) |

### Duration

`Duration` is the campaign's wall time, from `provenance.json`: `execution.started_at` to `execution.completed_at` for a local campaign on any backend and any `num_workers`, or the fleet's `started_at` to `completed_at` for a server campaign. It leaves out the ELF build and the golden run, which come before the campaign, and counts loading the golden, drawing the fault list, the injections, the classification and writing the results. It is to the second, since the provenance times are whole seconds: on one worker it can read up to a second off `Injection time` (`247s` next to `247.1s`). `Injection time` is every row's `execution_time` added: with N workers it is up to N times the wall time (2.5 to 3.9 times measured with 4). `Avg per inject` is that sum over the rows.

```text
  Duration:        121s (2.0m)
  Injection time:  473.5s (7.9m), every row's time added over 4 workers
  Avg per inject:  2.37s
```

A `results.txt` written by hfim before 1.25.1 labels the rows' times added `Duration`, with no `Injection time` line; so does every campaign a Server runs until its core is updated to 1.25.1.

When the wall time is not known, `results.txt` has no `Duration` line and gives `Injection time` alone: a server campaign merged by an older hfim, a `provenance.json` without times, rows that are not the ones its run counted (`injections_completed` plus `injections_failed`), a server campaign some of whose indices have no `provenance.json`, or one with no index running for more than 10 minutes (a resumed campaign, such as a job reclaimed from a dead worker after the others finished).

## sampling.json

Written by a campaign with a `sampling:` block, in the campaign directory and as the `sampling` field of `metadata.json`. How the stop works is in [Statistical sampling](../manual/statistical-sampling.md). Trimmed from a real QEMU campaign that stopped at 400 of a cap of 2000:

```json
{
  "rule": {"margin": 0.05, "confidence": 0.95, "outcome": "masked", "min_injections": 100,
           "batch": 50, "strata": "by_size", "interval": "wilson"},
  "cap": 2000,
  "checkpoints": [100, 150, 200, 250, "...", 2000],
  "stop_index": 400,
  "stop_reason": "margin_reached",
  "binding_outcome": "masked",
  "discarded_past_stop": 22,
  "history": [
    {"checkpoint": 350, "binding": "masked", "half_width": 0.051115291876740465, "valid": 350},
    {"checkpoint": 400, "binding": "masked", "half_width": 0.047931807984955443, "valid": 400}
  ],
  "n": 400, "valid": 400, "excluded_framework_rows": 0,
  "counts": {"masked": 237, "sdc": 0, "detected": 0, "crash": 0, "timeout": 163, "...": 0},
  "estimates": {
    "masked": {"estimate": 0.5925, "lower": 0.5436883047891221, "upper": 0.639551920759033,
               "half_width": 0.047931807984955443, "method": "wilson", "n": 400, "successes": 237},
    "sdc": {"estimate": 0.0, "lower": 0.0, "upper": 0.009512294334296505,
            "half_width": 0.004756147167148252, "method": "wilson", "n": 400, "successes": 0,
            "rule_of_three_upper": 0.007489330683884975}
  },
  "population": {
    "zones": {"registers": {"sites": 6, "bits_per_site": 64, "what": "x10, x11, x12, x13, x14, x15",
                            "faults_per_site": 64, "space": 384, "population": 340608}},
    "instants": {"count": 887, "how": "icount: instruction count uniform in [275, 1161]"},
    "notes": [], "with_replacement": true
  },
  "leveugle_n_p05": 385,
  "notes": ["one zone: strata has nothing to weight; the estimate is the simple random sample's"],
  "identity": {
    "binary": "elf-image-v1:7062fe6f28a69c95f656b4daedcc3d544f64d5b1a7698ff2ffb1c01e0f4611fd",
    "golden": "sha256:466bea43350622f502cfcd052ea313285dab55ac30ec0022f18e0d49f10812f8",
    "fault_model": "single_bit_flip", "backend": "qemu", "multi_bit_count": 1,
    "injection_window": "icount: instruction count uniform in [275, 1161]"
  }
}
```

| Field | Meaning |
|---|---|
| `rule` | the `sampling:` block with its defaults filled in |
| `cap` | `num_injections` |
| `checkpoints` | the injection counts where the stop is checked: `min_injections`, every `batch`, the cap |
| `stop_index` | k: the campaign's results are injections 1 to k |
| `stop_reason` | `margin_reached`, `cap_reached`, `interrupted` (Ctrl-C), or `continue` when the run ended for another reason before the rule stopped it |
| `binding_outcome` | the monitored outcome with the widest interval at the last checkpoint |
| `discarded_past_stop` | injections that finished after index k; they are not in the results |
| `history` | one entry per checkpoint reached: the widest half-width and the valid rows it was computed on |
| `n`, `valid`, `excluded_framework_rows` | rows in the results, [valid rows](glossary.md), and the `unknown`, `infrastructure_failure` and error rows left out of the rates |
| `counts` | rows per outcome, over the valid rows |
| `estimates` | per outcome (`masked`, `sdc`, `detected`, `crash`, `timeout`, `failure`, and every other outcome the campaign produced): `estimate`, `lower`, `upper`, `half_width`, `method`, `n`, `successes`; `rule_of_three_upper` when `successes` is 0 |
| `population.zones` | per zone: `sites`, `bits_per_site`, `faults_per_site` (C(bits, k) for a k-bit fault), `space` (sites x faults per site), `population` (space x instants), and `what` it measured. `sites` and `population` are `null` when HFIM cannot size the zone |
| `population.instants` | how many injection instants the window holds, and the window |
| `population.with_replacement` | `sampling_with_replacement` |
| `leveugle_n_p05` | the Leveugle sample size for this margin and confidence at p = 0.5 |
| `leveugle_n_p05_finite` | without replacement, one zone of known size: the same with the finite-population correction |
| `stratified` | several zones of known size with `strata: by_size`: per outcome, the size-weighted estimate, its variance, effective n and interval, and `notes`, which names a zone with no valid injection |
| `notes` | what the estimate refers to, for example a `cache_lines: valid` conditioned population |
| `identity` | what two campaigns must share for [`hfim sampling combine`](../manual/statistical-sampling.md#combining-campaigns-into-one-total): ELF image hash, golden record key, fault model, backend, `multi_bit_count`, injection window |

The campaign file, whose SHA-256 `provenance.json` records under `inputs.config`, holds the `sampling:` block; `provenance.json` has no field of its own for it.

## marker_readback.csv

QEMU writes one row per selected variable per injection. A variable’s `record_at_injection` overrides the group default. With several workers, use `injection_id` to match rows to injections because the file can be out of order. The value is read with the machine halted at the injection point, before the fault is applied.

| Column | Meaning |
|---|---|
| `format` | row format version (3 adds `injection_id`) |
| `symbol` | the observable |
| `pc` | where the machine was halted |
| `hit_instance` | which execution of that address |
| `size` | bytes read, at most 64 |
| `size_source` | `elf`, or `fallback` (4 bytes) when the symbol has no size |
| `truncated` | `yes` when the symbol is larger than 64 bytes |
| `raw_hex` | the bytes |
| `value` | little-endian integer, for sizes 1, 2, 4, 8 |
| `typed_value` | the value decoded with the declared or debug-info type |
| `injection_id` | one-based injection number, also present on read errors |

## Per-injection files

### QEMU: `injections/NNNN/`

| File | Written | Contents |
|---|---|---|
| `output.txt` | `save_uart_output: true` | the console output of the run |
| `state.json` | `save_observable_state: true` and outcome `sdc` | the observables as the faulty run left them |
| `registers.json` | `save_register_dump: true` | `pc` and the integer registers at the injection: `x0` to `x31` on RISC-V, `x0` to `x30` and `sp` on AArch64, `r0` to `r15` on Arm |
| `injections.csv` | parallel and server campaigns | this injection's row, merged into the campaign's `injections.csv` |
| `provenance.json` | parallel and server campaigns | this injection's provenance, merged into the campaign's |

```json
{
  "variables": {
    "result": {
      "address": "0x800001e0",
      "size": 512,
      "value": [0, 1, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 8388752, 233]
    }
  }
}
```

In this `state.json`, entry 12 should be `144`. A `masked` run writes no `state.json`: its state equals the golden run.

### gem5: `injection_NNNN/`

| File | Contents |
|---|---|
| `injection_report.json` | what the gem5 controller planned and applied; the authoritative record of the fault |
| `state_dump.json` | registers and observables at `fim_exit` |
| `gem5_stdout.log`, `gem5_stderr.log` | simulator output |
| `stats.txt` | gem5 statistics (`simInsts`, `simTicks`) |

### RTL: `rtl_evidence/`

One `injection_NNNN.json` per injection, numbered by `injection_id`.

| Field | Contents |
|---|---|
| `version` | `1` |
| `requested` | the row's `name` (`xN`, an element, an address), the `target` the testbench was asked to write, the `cycle`, the `bit` (or the memory `address`, `size` and `bits`), the `family`, the `model`, the `mask` and `budget_cycles`; on a design of several cores the `core`, and in `breakpoint` mode the `arrival` (`hit_instance`, its `cycle`, its `core`, the `cores` arriving on that cycle) |
| `observed` | the testbench's JSON line for the run, or `{"error": ...}` when it gave none |
| `error` | the row's error message, if any |

## Golden run files

A [golden run](../manual/running-campaigns.md#the-golden-run) is stored under `golden/<benchmark>/<record key>/`. The key identifies the inputs that produced the run.

| File | Contents |
|---|---|
| `trace.json` | the golden run's trace, including `fim_init` and `fim_exit` instruction counts |
| `expected_output.txt` | the console output |
| `observable_state.json` | the observables at `fim_exit` |
| `initial_registers.json`, `final_registers.json` | registers at the start and end |
| `icount.json` | instruction counts from the icount plugin |
| `checkpoints/<key>/snapshot.qcow2` | the QEMU checkpoint image, for campaigns with `checkpoint:` |
| `rtl_checkpoints.bin` | RTL, a package whose manifest says `checkpoints: true`: the golden's checkpoints, named with their SHA-256 in `trace.json` (`rtl.checkpoints`). See [RTL backend](../backends/rtl-reference.md#checkpoints-and-early-stop) |
| `envelopes/<key>/envelope.json` | the stack envelope (`stack_sp_min`, `stack_sp_initial`, `stack_sp_method`, probe counts), for a `.stack-live` campaign in `icount` or `timer` mode on QEMU |

## Files kept in git

A campaign repository commits `injections.csv`, `faultlist.json`, `metadata.json`, `provenance.json`, `report.tsv` and `results.txt`. The per-injection tree is ignored and goes to a results store with `hfim results push`, see [Boards](../boards/README.md#results-in-a-campaign-repository).


## Bounded gem5 stderr

Set `FIM_GEM5_STDERR_SPILL=1` in the worker environment to enable bounded
stderr capture for native full-system gem5. It uses the same setting for the
golden run and each injection. The controller reads the setting on the
worker. The campaign YAML and client command are unchanged.

`FIM_GEM5_STDERR_MAX_BYTES` sets the per-run storage budget in bytes. It
defaults to 67,108,864 (64 MiB). The budget covers the log, compressed
sidecar and index, including their temporary names. The capture charges
each file in filesystem allocation blocks before writing it. The budget
covers file data. Directory metadata and other gem5 outputs such as
stdout, statistics and checkpoints use their regular storage. When a run
directory is reused, the new attempt supersedes its earlier stderr
capture. With or without the capture, an injection first removes the
statistics, injection report, state dump and guest output an earlier
attempt left in its directory, so a run that ends before writing its own
is never judged with them. The injection owns its directory from that
removal until its own records are read: an attempt that starts while
another still runs in the same directory removes nothing, launches no
gem5 and is recorded as an infrastructure failure. Use a new directory
to keep the earlier attempt.

`FIM_GEM5_STDERR_MIN_FREE_BYTES` optionally sets a free-space floor on
the filesystem containing the run directory. The default is zero.
Workers using the floor on the same filesystem serialize allocation
checks while reserving new blocks. This protects the floor against other
bounded stderr captures. Account for other writers and gem5 artifacts
when choosing the floor. Use a run directory below the filesystem's
mount point.

- Small logs use the original bytes in `gem5_stderr.log`. At the default
  budget they can remain plain up to 4 MiB. A smaller budget can cause an
  earlier switch to compressed capture.
- Large logs keep the exact original bytes in `gem5_stderr.full.zst`.
  The `gem5_stderr.log` view retains non-warning text and context around
  diagnostic records. It counts omissions of the repeated exact
  bad-address warning. The view and any buffered line are capped at
  8 MiB each.
- The commit marker is `gem5_stderr.spill.json`. Its `sidecar` Boolean
  identifies where the original bytes are. The `bytes` and `sha256`
  fields describe the complete original. A compressed capture also
  records the view and sidecar sizes, its prefix and omission counts and
  selected diagnostic offsets in the original.

Keep the index, log and any sidecar together. Read the original through
the verified restore command.

```bash
python3 -I fim/core/stderr_spill.py restore "$RUN_DIR" > "$RESTORED_LOG"
```

Compressed captures use checksummed zstd frames and require the system
`libzstd` library for capture and restore. The command writes the
original bytes in order and returns zero after verifying the byte count
and SHA-256. A downstream program can consume the stream directly if it
also checks the restore process exit status. Treat any bytes from a
failed restore as incomplete.

An exceeded cap, low-space refusal, write error or incomplete helper
leaves an infrastructure failure with a reason in the injection row.
Any `gem5_stderr.log.part`, `gem5_stderr.full.zst.part` or
`gem5_stderr.spill.json.tmp` files retain partial evidence. The restore
command refuses a missing commit marker or unfinished capture.
