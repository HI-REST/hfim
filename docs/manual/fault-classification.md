# Fault classification

An HFIM campaign injects one fault per run and compares each run with the golden run: the same program executed once without any fault. When a run ends, HFIM gives it exactly one outcome. This page lists the five outcomes and shows how HFIM decides between them, in the order its classifier checks them. The first check that holds decides the outcome, so the order matters as much as the checks.

## Outcomes

Each injection gets one of these five values in the `outcome` column of [`injections.csv`](../reference/output-files.md#injectionscsv), the comma-separated file with one row per injection.

<!-- BEGIN shared/outcomes.md -->
| Outcome | Program finished | Output correct | Condition |
|---|---|---|---|
| `masked` | yes | yes | observable state identical to the golden run |
| `sdc` | yes | no | observable state differs, no error reported |
| `detected` | yes | no | the benchmark's own check reported the error (`fim_exit(1)`) |
| `crash` | no | | exit code above 1, CPU exception, or a crash pattern on the console |
| `timeout` | no | | time limit or instruction limit exceeded |
<!-- END shared/outcomes.md -->

`sdc` stands for silent data corruption: the program finished normally and nothing reported an error, but its result is wrong.

## The order HFIM checks

The classifier reads the evidence of a finished run (its console output, its exit code, whether a limit stopped it, the error message the backend recorded, and the observable variables read at the end) and walks six checks from top to bottom.

![A finished injection goes through six checks in order, and the first that holds decides the outcome: a framework failure gives infrastructure_failure, a crash pattern on the console gives crash, a time or instruction limit gives timeout, the backend's crash verdict or a run cut short with an error gives crash, fim_exit(1) or the detection string gives detected, and a result equal to the golden run gives masked; otherwise the outcome is sdc.](../assets/figures/fault-classification-light.svg#only-light)
![A finished injection goes through six checks in order, and the first that holds decides the outcome: a framework failure gives infrastructure_failure, a crash pattern on the console gives crash, a time or instruction limit gives timeout, the backend's crash verdict or a run cut short with an error gives crash, fim_exit(1) or the detection string gives detected, and a result equal to the golden run gives masked; otherwise the outcome is sdc.](../assets/figures/fault-classification-dark.svg#only-dark)

Before these checks, HFIM compares the fault the backend reports applying with the fault the row documents. On gem5, the injection report must give the row's instruction count, 0 included, and, when the row sets a bit mask, that mask. The instruction count is checked for every target, including those whose injector draws its own bits. A report that differs, or does not state a field it is checked on, means the run measured another fault, so its row is `infrastructure_failure` whatever happened in the run afterwards, a timeout, a crash or gem5's exit after the run included. No check below and no target rule changes it, and the campaign records the row as `infrastructure_failure` when the run ends. The `error_message` column starts with `infrastructure failure: injection rejected` and names the field that differed. The rule is the same in a sequential campaign, with `num_workers` above 1, and in a faultlist replay.

1. **Framework failure.** If the error message says the fault was never applied (the simulator failed to start or exited immediately, the debugger failed to connect, or the run ended before the fault was written), that the run left no record of how it ended, that the debugger refused or did not answer a resume of the program after the fault (also the resume after a state capture), that the icount plugin could not vouch that the stop landed on the drawn instruction, or that the console output could not be read to its end, the outcome is `infrastructure_failure`. This run measured nothing about the chip, so it is kept out of the `masked`, `sdc`, `detected`, `crash` and `timeout` rates. It comes first: a crash report on the console of a run without a fault is not the fault's doing.
2. **Crash pattern on the console.** If the console output contains any string from `crash_patterns`, the outcome is `crash`. This comes before the limit because an operating system that halts after a fatal error then sits idle until the time limit, and the crash is the real cause.
3. **Time or instruction limit.** If the wall-clock limit or the instruction limit stopped the run, the outcome is `timeout`.
4. **Crash.** If the backend's crash verdict is set, the outcome is `crash`. For a run that did not complete, an exit code above 1 or any error message also gives `crash`.
5. **Detected.** If the program ended with `fim_exit(1)`, or its console output contains `detection_string`, the outcome is `detected`.
6. **Masked or sdc.** HFIM compares the result with the golden run: the observable variables when the campaign names them, otherwise the console output. Equal gives `masked`; different gives `sdc`.

A consequence of this order surprises some readers: a run that reports a detected error and then hangs is a `timeout`, not `detected`, because the limit check comes before the detection check.

## How masked and sdc are decided

The campaign names the observable variables, usually in the file that every campaign of the benchmark includes. At `fim_exit`, HFIM reads them from the simulated memory and compares each one with its value in the golden run.

```yaml
# campaigns/fibonacci/fibonacci.yaml
benchmark: fibonacci
observable_outputs:
  comparison: exact
  variables:
    - name: result
```

With `comparison: exact`, any difference makes the run `sdc`. With `comparison: tolerance`, a variable's `tolerance` sets how far its value may drift before the run counts as `sdc`. An observable must be a file-scope `volatile` variable; [What counts as correct](campaign-configuration.md#what-counts-as-correct) lists every key.

The `sdc_details` column names what differed. Here is a memory campaign on `fibonacci` in which HFIM flipped bit 4 of one byte of `result[]`:

```text
injection_id,timestamp,instruction_count,target_type,target_name,original_value,faulty_value,bit_position,hit_instance,actual_pc,outcome,...
2,2026-09-16T12:46:43,942,memory,0x80000210,0x8,0x18,4,0,0x8000021e,sdc,...
```

The byte held 8 and held 24 after the flip, the program still ended with `fim_exit(0)`, and `sdc_details` reads `result[6]: expected 8, got 24`. The `state_match` column is `True` when the observables equal the golden run, `False` when they differ, and empty when no state was compared.

Without `observable_outputs`, HFIM compares the console output with the golden run's console output instead. By default it ignores leading and trailing whitespace; `comparison_mode: strict` compares byte for byte. The console output is the program's own output where the backend can isolate it. When the backend reads the program's output as separate streams (gem5: the UART a full-system script writes to `simout`; on SE with hfim-sim-gem5 23.5.0 and later, the program's stdout and stderr), HFIM compares the bytes of each stream with the golden run's same stream: a carriage return, a byte that is not valid text and text that moved from stdout to stderr are differences, and the default mode only drops leading and trailing whitespace of each stream. `detection_string` and `crash_patterns` are searched in each stream on its own, so a marker never spans the end of stdout and the start of stderr. Each stream is searched as written and with its line endings read as LF (CRLF and a lone CR), as earlier releases read the output: a marker that ends in LF, such as a YAML literal block, matches a line that ends in CRLF, and a CRLF marker matches as written. When such a run left its streams out, there is no output of the program to read: `detection_string` and `crash_patterns` find nothing in gem5's own console, and the run is `infrastructure_failure` (the error message says the run has no guest output of its own to compare) unless its exit code, a limit, a crash or its observables decide it. A golden run measured before HFIM recorded the streams (measurement version 4, HFIM 1.18.3 and earlier) has only text: HFIM measures a new golden run for it, and a run with streams is never compared with a golden run without them (or the other way round): the row is `infrastructure_failure`, and the error message says to measure the golden run again. Older gem5 packages mix the program's output into gem5's own console, which then includes host text such as gem5's banner, and HFIM reads and compares that console as before. Observables are the safer choice, because a fault can corrupt a printed line without changing the result, or the reverse. The campaign log says which comparison is active, for example `Comparison mode: variable-based`.

When `observable_outputs` is set but HFIM could not read the variables at the end of a run, the run cannot be compared. If the console output shows a simulator abort (a gem5 `panic:` or `fatal:`, a failed assertion, a segmentation fault), the outcome is `crash`; otherwise it is `infrastructure_failure`. HFIM never falls back to the console in this case, because a benchmark that publishes its result in memory often prints nothing, and every run would then look `masked`.

## How detected is decided

The benchmark checks its own result, for example by computing it twice, and ends with `fim_exit(1)` when the check fails. Exit code 1 means `detected`, not `crash`. The observables are not compared for such a run.

A campaign can also set `detection_string`. If that exact text (case-sensitive) appears anywhere in the console output, the run is `detected` (on a backend that reads separate streams, within one stream, with the line endings described above). For a benchmark with observables and no `completion_patterns`, the detection string also ends the run when it appears, so HFIM does not wait for the time limit.

```yaml
detection_string: "MISMATCH"
```

## How crash is decided

Each backend turns its raw evidence into one crash verdict, and the classifier trusts that verdict. A run is a crash when:

- the exit cause or error message contains an abort signature: `panic`, `abort`, `fatal`, `segfault`, `segmentation fault` or `page table fault`;
- the run did not complete and the program exited with a code above 1 (`fim_exit(2)` is `FIM_EXIT_CRASH`);
- the debugger lost the target and there is no exit status at all;
- the console shows a string from `crash_patterns` (check 2 above).

```yaml
crash_patterns:
  - "ZEPHYR FATAL ERROR"
```

A run stopped by a time or instruction limit is a `timeout`, not a crash, unless its console also shows a string from `crash_patterns`. A run whose error message says the fault was never applied is never a crash.

## How timeout is decided

Every injection has a wall-clock limit, and a run that exceeds it is `timeout`. You can add an instruction limit, which stops a run that executes too many instructions.

| Key | Default | Effect |
|---|---|---|
| `timeout` | required | wall-clock limit per injection, in seconds, or `auto` |
| `timeout_factor` | `1.5` | with `auto`: the limit is this multiple of the golden run time |
| `timeout_floor` | `30` | with `auto`: the limit is never below this many seconds |
| `injection_timeout` | unset | exact limit in seconds; replaces `timeout`, `auto` included |
| `hang_icount_factor` | unset | instruction limit, as a multiple of the golden run's instruction count |
| `crash_patterns` | empty | console strings that end the run as `crash` |

With `timeout: auto`, the limit is `max(timeout_floor, ceil(timeout_factor * golden_execution_time))`. A wall-clock limit depends on how loaded the host is, so the same injection can finish on an idle machine and time out on a busy one. The instruction limit does not depend on the host. Keep both because a run stalled waiting on a device can stop executing instructions. The `timed_out` column is `True` for either limit. The [`hang_cutoff` column](../reference/output-files.md) is `True` only when the backend confirms that the instruction limit stopped the run. A run that stopped making progress leaves it `False`. [Time limits](campaign-configuration.md#time-limits) has the full rules.

## Outcomes outside the five

Two more values describe HFIM itself rather than the chip: `infrastructure_failure` (the fault was never applied, or the run could not be compared) and `unknown` (there was neither an observable nor a golden console output to compare with). `results.txt` and `metadata.json` compute the chip outcome percentages over the remaining rows, the `VALID` count, and show these two values as a share of all rows.

On gem5, some fault targets refine the outcome after the six checks, using what the simulator saw inside the hardware structure:

| Target | Rule applied after classification |
|---|---|
| [Cache ECC](fault-targets/cache-ecc.md) (error-correcting code) | the decoder detected 2 bits: `detected`. The decoder corrected the bit but the run reads as `sdc`: `masked`. The faulty line was evicted unread: `latent_clean` or `latent_dirty`. A check-bit fault miscorrected a clean bit: `ecc_false_correct` |
| [Cache tags](fault-targets/cache-tags.md) | a lookup matched the wrong line: `tag_false_hit`. A hit became a miss: `tag_false_miss`. No lookup used the corrupted tag: `tag_latent` |
| [NVM tags and endurance](fault-targets/nvm-tags.md) (non-volatile memory) | a cell exceeded its write endurance: `stuck_after_wear`, whatever the program did |

These values describe the chip, so they count in the rates. Their pages explain each one. None of these rules applies to a row that is already `infrastructure_failure`: that run measured no fault outcome, so what the simulator saw inside the structure does not describe the fault the row documents.

## Differences between backends

The checks are the same on every backend: QEMU, gem5, OVP (the Open Virtual Platforms simulator) and real hardware. What changes is where the evidence comes from.

| | QEMU | gem5 | OVP | Hardware |
|---|---|---|---|---|
| Instruction limit | an instruction-counting plugin inside QEMU; needs `injection_mode: icount` | on a full-system platform (`gem5_platform`, hfim-sim-gem5 23.5.0 or later) gem5 stops the run at `--max-insts`; SE and Ruby have none, so a campaign that sets `hang_icount_factor` there is refused | required: `hang_icount_factor` above 1.0; the driver stops the run at that budget | not available; a campaign that sets `hang_icount_factor` is refused |
| Compared output | the UART | full-system platform: the UART the script writes to `simout`; SE: the program's stdout and stderr, which hfim-sim-gem5 23.5.0 and later write to `guest_stdout.txt` and `guest_stderr.txt` when HFIM asks (`guest_output`), each compared as bytes; on older packages a `simout` the configuration script writes, else gem5's whole console, host text included | the program's console | the board's console |
| State read at `fim_exit` | through GDB (the GNU debugger) | written by HFIM's controller inside gem5 to `state_dump.json` | the bytes the OVP driver reads when the program exits | through GDB |
| Crash evidence | exit code and debugger errors | exit code and abort messages; a run that completed is not a crash only because gem5 exits non-zero on teardown | a trap in the program, reported with its `mcause` (the RISC-V trap cause register) | a run that neither completed nor timed out, or a `crash_patterns` match |

On OVP, a fault that never landed before the program ended is `infrastructure_failure`, not `masked`.

## Comparing rates between campaigns

Rates are comparable only between campaigns that use the same observable variables and the same limits. A tighter time limit turns slow runs into `timeout`, and a different set of observables changes what counts as `sdc`. `provenance.json` records the `timeout` and a hash of the campaign file and of every file it includes, so you can check before you compare.

When a campaign has `detected` rows, `results.txt` also prints a `DMR Effectiveness` line (DMR is dual modular redundancy, computing the result twice): `detected / (detected + sdc + crash)`, the share of harmful faults that the benchmark's own check caught.

See also: [Campaign configuration](campaign-configuration.md) · [Writing a benchmark](writing-a-benchmark.md) · [Output files](../reference/output-files.md) · [Configuration keys](../reference/configuration-keys.md)
