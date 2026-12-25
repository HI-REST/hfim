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

1. **Framework failure.** If the error message says the fault was never applied (the simulator failed to start or exited immediately, the debugger failed to connect, or the run ended before the fault was written), that the run left no record of how it ended, that the debugger refused or did not answer a resume of the program after the fault (also the resume after a state capture), that on QEMU the machine stopped after the fault for a reason nobody asked for (a signal, or a breakpoint other than the state capture's; the message names the reason, the signal and the PC), or the debugger lost the machine or saw the program end and QEMU gave no exit status within 15 s, that the icount plugin could not vouch that the stop landed on the drawn instruction, that the console output could not be read to its end, or that the debug link or the console of a board was lost during the run, before or after the fault ([Hardware](../backends/hardware.md#when-a-link-to-the-board-is-lost)), the outcome is `infrastructure_failure`. This run measured nothing about the chip, so it is kept out of the `masked`, `sdc`, `detected`, `crash` and `timeout` rates. It comes first: a crash report on the console of a run without a fault is not the fault's doing.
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

When `observable_outputs` is set but HFIM could not read the variables at the end of a run, the run cannot be compared. If the run reaches this comparison without an outcome, a simulator abort signature can give `crash`. Without that evidence the row is `infrastructure_failure`. HFIM never falls back to the console in this case, because a benchmark that publishes its result in memory often prints nothing, and every run would then look `masked`.

## How detected is decided

The benchmark checks its own result, for example by computing it twice, and ends with `fim_exit(1)` when the check fails. Exit code 1 means `detected`, not `crash`. The observables are not compared for such a run.

A campaign can also set `detection_string`. If that exact text (case-sensitive) appears anywhere in the console output, the run is `detected` (on a backend that reads separate streams, within one stream, with the line endings described above). For a benchmark with observables and no `completion_patterns`, the detection string also ends the run when it appears, so HFIM does not wait for the time limit.

```yaml
detection_string: "MISMATCH"
```

## How crash is decided

Each backend turns its raw evidence into one crash verdict, and the classifier trusts that verdict. A run that reaches the crash checks can be classified as `crash` on this evidence.

- the exit cause or error message contains an abort signature: `panic`, `abort`, `fatal`, `segfault`, `segmentation fault` or `page table fault`;
- the program called `fim_exit` with a code other than 0 and 1 (`fim_exit(2)` is `FIM_EXIT_CRASH`), a negative code included. The console and the observables of such a run are still read, but they do not decide its outcome;
- the run did not complete and its process exit code is above 1;
- the run did not complete, there is no exit status at all, and an error message that is not a framework failure (check 1) says why;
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

### How gem5 reports a simulator failure

On a named full-system gem5 platform, HFIM records `infrastructure_failure` when the simulator's process status matches a host diagnostic on its stderr and HFIM has no verified guest exit result. A fatal diagnostic with a gem5 source location matches status 1. A source-located panic or a recognized assertion matches SIGABRT (status -6 or 134). With SIGABRT, gem5's abort line followed by its libc backtrace header also supplies evidence, including for a renamed simulator binary. A verified `fim_exit` probe and its return value still supply the guest result. A stop caused by an error the [cache ECC](fault-targets/cache-ecc.md#how-hfim-applies-the-fault) detected is not a simulator failure: that row is `detected`.

For example, if gem5 prints a source-located fatal containing `Received error response packet` and exits with status 1 without a verified guest exit, the row is `infrastructure_failure`. HFIM records the status and evidence in `error_message`. The row remains in the CSV, with `timed_out` and `hang_cutoff` both false, and is excluded from outcome rates and the valid sampling count. If an error response packet diagnostic or the cache assertion `!is_error` appears without a matching status or an independent end record, HFIM also excludes the row with the reason in `error_message`.

A bare fatal message can still give `crash` through the legacy fallback. In syscall emulation (SE), gem5 can report guest faults with panic and fatal messages, so the existing SE crash checks still apply. An actual instruction-limit stop can still give `timeout` with `hang_cutoff` true when the simulator stdout records the limit and the exact committed count. A legacy limit reported only on stderr can give `timeout` with `hang_cutoff` false. [Output files](../reference/output-files.md#injectionscsv) describes the exact count requirements.

## Outcomes outside the five

Two more values describe runs without a usable guest outcome. HFIM records `infrastructure_failure` when the framework could not apply or verify the fault or establish the guest outcome, and `unknown` when there was neither an observable nor a golden console output to compare with. `results.txt` and `metadata.json` compute the chip outcome percentages over the remaining rows, the `VALID` count, and show these two values as a share of all rows.

On gem5, some fault targets refine the outcome after the six checks, using what the simulator saw inside the hardware structure:

| Target | Rule applied after classification |
|---|---|
| [Cache ECC](fault-targets/cache-ecc.md) (error-correcting code) | a read hit an error the code cannot correct (two wrong bits under SECDED, an odd number under parity, in the data or the check bits): `detected`, whatever happened after it. No read of that cache saw the fault and the run ended `masked`: `latent_clean` or `latent_dirty`; any other outcome stays. A check-bit fault miscorrected a clean bit: `ecc_false_correct` |
| [DRAM ECC](fault-targets/dram.md#dram-ecc) | the fault left a word with two wrong bits, none with more, and the run ended `sdc`, `crash` or `timeout`: `detected` |
| [Cache tags](fault-targets/cache-tags.md) | a lookup matched the wrong line: `tag_false_hit`. A hit became a miss: `tag_false_miss`. No lookup used the corrupted tag: `tag_latent` |
| [NVM tags and endurance](fault-targets/nvm-tags.md) (non-volatile memory) | a cell exceeded its write endurance: `stuck_after_wear`, whatever the program did |

These values describe the chip, so they count in the rates. Their pages explain each one. None of these rules applies to a row that is already `infrastructure_failure`: that run measured no fault outcome, so what the simulator saw inside the structure does not describe the fault the row documents.

## Differences between backends

The checks are the same on every backend: QEMU, gem5, OVP (the Open Virtual Platforms simulator), RTL (the CPU design in a Verilator testbench) and real hardware. What changes is where the evidence comes from.

| | QEMU | gem5 | OVP | Hardware |
|---|---|---|---|---|
| Instruction limit | an instruction-counting plugin inside QEMU; needs `injection_mode: icount` | on a full-system platform (`gem5_platform`, hfim-sim-gem5 23.5.0 or later) gem5 stops the run at `--max-insts`; SE and Ruby have none, so a campaign that sets `hang_icount_factor` there is refused | required: `hang_icount_factor` above 1.0; the driver stops the run at that budget | not available; a campaign that sets `hang_icount_factor` is refused |
| Compared output | the UART | full-system platform: the UART the script writes to `simout`; SE: the program's stdout and stderr, which hfim-sim-gem5 23.5.0 and later write to `guest_stdout.txt` and `guest_stderr.txt` when HFIM asks (`guest_output`), each compared as bytes; on older packages a `simout` the configuration script writes, else gem5's whole console, host text included | the program's console | the board's console |
| State read at `fim_exit` | through GDB (the GNU debugger) | written by HFIM's controller inside gem5 to `state_dump.json` | the bytes the OVP driver reads when the program exits | through GDB |
| Crash evidence | exit code and debugger errors | exit code and abort messages; a run that completed is not a crash only because gem5 exits non-zero on teardown | a trap in the program, reported with its `mcause` (the RISC-V trap cause register), or `fim_exit` with a code other than 0 and 1 | a run that neither completed nor timed out, `fim_exit` with a code other than 0 and 1, or a `crash_patterns` match |

On OVP, a fault that never landed before the program ended is `infrastructure_failure`, not `masked`.

On RTL the limit is in clock cycles: a run past `hang_icount_factor` times the golden's cycles (10 by default) is `timeout`. The compared output is the observables the testbench reads from its RAM when the program writes the exit device; openC906's UART is the run's output, used as on QEMU (a `detection_string`), and PicoRV32 has none. A run ends as `crash` at the first exception the core takes, named by its cause, and a program that ends with a `fim_exit` code other than 0 and 1 is `crash` too. A fault the testbench did not write as asked, or whose cycle the run never reached, is `infrastructure_failure`. With hfim-sim-rtl 0.5.0 the testbench also says whether the model's whole state at the end of the run equals the golden's: a `masked` row then has `masked_state` `state_equal` (the fault left no trace) or `latent` (the result is right, but some state still differs, such as a register the program never reads again). The split is a sub-label: the row stays `masked` and every rate is unchanged; `results.txt` counts both. A row without it (an older package, or any other outcome) has the column empty. See [RTL backend](../backends/rtl-reference.md#results).

### Crash and timeout on each backend

The same fault can be `crash` on one backend and `timeout` on another. This table says what ends a run as each, from the evidence each backend has. On every backend a `crash_patterns` match on the console is `crash`, and it comes before the limit (check 2 above).

| Backend | `crash` | `timeout` | An exception the program does not handle (bare metal, `mtvec` 0) |
|---|---|---|---|
| QEMU | `fim_exit` with a code above 1 or an abort signature in the error message. HFIM does not watch the guest's traps | the wall-clock `timeout`, or with `injection_mode: icount` the instruction limit from `hang_icount_factor` | the hart jumps to `mtvec` and loops there until a limit: `timeout` |
| gem5, syscall emulation (SE) | gem5's own panic or fatal message for a guest fault, `fim_exit` with a code above 1, or an exit code above 1 of a run that did not complete | the wall-clock `timeout`, or gem5's tick limit; SE has no instruction limit | gem5 can report the guest fault with a panic or fatal message: `crash` |
| gem5, full system (`gem5_platform`) | an abort signature in gem5's exit cause, or `fim_exit` with a code above 1. A gem5 process failure that its status and stderr confirm is `infrastructure_failure` | the wall-clock `timeout`, the instruction limit (`--max-insts`, from `hang_icount_factor`), the tick limit, and for a single-run image the UART line limit | the script reports a run that stopped committing as the instruction limit: `timeout` |
| OVP | the hart trapped and reached the reset trap vector with no handler installed; the message gives `mcause`, `mepc` and `mtval`. Or the program accessed an address outside memory, or `fim_exit` with a code other than 0 and 1 | the instruction budget from `hang_icount_factor` only. A run the wall-clock `timeout` kills is `infrastructure_failure` | `crash`, also when an access outside memory stops the model before the trap |
| RTL, PicoRV32 | the core trapped (illegal or misaligned instruction, `ebreak`), or it accessed an address outside the RAM and the exit device, or `fim_exit` with a code other than 0 and 1 | the cycle budget, `hang_icount_factor` (10 by default) times the golden's cycles. A row the wall-clock cap stops first is `infrastructure_failure` | `crash`, at the trap |
| RTL, openC906 | the first exception the core takes, named by its cause (`trap: load access fault (mcause 5), ...`). An address outside the map gets a bus error, which the core turns into an access fault. Or `fim_exit` with a code other than 0 and 1 | as on PicoRV32 | `crash`, at the first exception |
| Hardware (a physical board) | the hart stopped before `fim_exit` for a reason other than the time limit, or `fim_exit` with a code other than 0 and 1 | the wall-clock `timeout` only: there is no instruction limit | not documented: it depends on whether the probe halts the hart on the exception. A hart that loops without a halt runs to `timeout`. A run that loses the debug link or the console is `infrastructure_failure`, neither `crash` nor `timeout` |

To compare two backends, count `crash` and `timeout` as one class (the program did not finish), unless both backends are seen to take the same trap. For example, openC906 on RTL ends a run as `crash` at the first exception, while on QEMU the same bare-metal ELF with `mtvec` 0 loops until the campaign's timeout, so the same fault is `timeout` there. Keep `infrastructure_failure` out of both sides: a wall-clock stop is `timeout` on QEMU, gem5 and hardware, but `infrastructure_failure` on OVP and RTL, where only the instruction or cycle budget counts as a hang. The rows must also name the same points: an `icount` row lands one instruction later on QEMU than on OVP ([Replaying on another backend](running-campaigns.md#replaying-on-another-backend)).

## Comparing rates between campaigns

Rates are comparable only between campaigns that use the same observable variables and the same limits. A tighter time limit turns slow runs into `timeout`, and a different set of observables changes what counts as `sdc`. `provenance.json` records the `timeout` and a hash of the campaign file and of every file it includes, so you can check before you compare.

Identical CSV column names can carry different reporting semantics across HFIM versions. Older readers could count some full-system gem5 process failures as `timeout` or `crash`. When HFIM excludes a row as `infrastructure_failure`, both the affected outcome count and the valid denominator change. Before comparing rates, check the HFIM version and source identity in `provenance.json` and compare the valid and excluded counts. A CSV label alone cannot establish the process status and simulator diagnostic needed to review an older result.

When a campaign has `detected` rows, `results.txt` also prints a `DMR Effectiveness` line (DMR is dual modular redundancy, computing the result twice): `detected / (detected + sdc + crash)`, the share of harmful faults that the benchmark's own check caught.

See also: [Campaign configuration](campaign-configuration.md) · [Writing a benchmark](writing-a-benchmark.md) · [Output files](../reference/output-files.md) · [Configuration keys](../reference/configuration-keys.md)


A full-system gem5 package can report that it could not model a response.
HFIM requires process status 86 and one complete stderr record such as
`FIM_SIMULATOR_STOP_V1 unmodeled_data_response`. The row preserves status
86 and the diagnostic, clears both timeout flags and contributes an
`infrastructure_failure` exclusion. The same record also supports
`unmodeled_store_response` and `unmodeled_cache_response`. An ambiguous
or missing record with the reserved status is an infrastructure failure
even if a guest completion artifact exists.

A failure to finish and verify an enabled
[bounded stderr capture](../reference/output-files.md#bounded-gem5-stderr)
also excludes the attempt. The diagnostic records the simulator's process
status when available.
