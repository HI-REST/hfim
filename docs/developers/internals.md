# Internals

## Repositories and packages

A campaign repository pins the versions it needs in `hfim.yaml`.

```mermaid
flowchart LR
  tpl["hfim-template-#lt;board#gt;"]
  repo["campaign repository<br/>hfim.yaml, board.yaml,<br/>benchmarks/, campaigns/"]
  core["hfim<br/>command"]
  sdk["hfim-sdk<br/>build.sh, hfim.h"]
  qemu["hfim-sim-qemu<br/>QEMU, icount plugin"]
  gem5["hfim-sim-gem5<br/>gem5.opt, FIM controller"]
  rtl["hfim-sim-rtl<br/>verilated cores, testbenches"]
  srv["hfim-server<br/>Gateway, workers"]

  tpl -- "hfim init copies the files" --> repo
  repo -- "campaign YAML, benchmark sources" --> core
  core -- "benchmark C, build target" --> sdk
  sdk -- "ELF" --> core
  core -- "manifest.yaml: binary, GDB, plugin paths" --> qemu
  core -- "manifest.yaml: gem5.opt, config scripts" --> gem5
  core -- "manifest.yaml: testbench per arch, targets.json" --> rtl
  core -- "hfim run --on: files over Server API v1" --> srv
  srv -- "results/#lt;campaign_id#gt;/ fetched back" --> repo
```

| Package | Version | Role | Depends on |
|---|---|---|---|
| hfim | 1.27.0 | CLI, campaign engine, fault models, classifier, Server provisioning | nothing in this list |
| hfim-sim-qemu | 9.2.5 | QEMU binaries per architecture, `gdb-multiarch`, `libicount_breakpoint.so` | hfim `>=1.27.0,<2` |
| hfim-sim-qemu-xuantie | 9.0.3 | the XuanTie fork of QEMU, its plugin and XuanTie's compiler, in a `linux/amd64` image | hfim `>=1.1,<2` |
| hfim-sim-gem5 | 23.9.0 | `gem5.opt` (classic and Ruby), DRAMsim3, config scripts | hfim `>=1.1,<2` |
| hfim-sim-rtl | 0.9.0 | Verilator 5.030, PicoRV32, openC906 and rocket4 verilated with HFIM's testbenches, their `targets.json`; a Docker image or a native install | hfim `>=1.26.0,<2` |
| hfim-sdk | 1.6.0 | build script (`--arch riscv32` from 1.6.0) and the `fim_init`/`fim_exit` contract | hfim `>=1.1,<2` |
| hfim-server | 1.7.18 | Gateway, workers, Redis ACL, systemd units | hfim `>=1.27.0,<1.28` |
| hfim-template-nezha-c906-qemu | 1.1.2 | board, startup code, benchmarks, campaigns | `simulator: hfim-sim-qemu-xuantie@9.0.2`, `sdk: "hfim-sdk>=1.3,<2"` |
| hfim-template-nezha-c906-gem5 | 1.3.0 | board, benchmarks, campaigns | `simulator: hfim-sim-gem5@23.9.0`, `sdk: "hfim-sdk>=1.5,<2"` |
| hfim-template-picorv32-baremetal-rtl | 0.6.0 | board, startup code, benchmarks, campaigns | `simulator: hfim-sim-rtl@0.8.0`, `sdk: "hfim-sdk>=1.6,<2"` |
| hfim-template-c906-baremetal-rtl | 0.6.0 | board, startup code, `mmult`, campaigns | `simulator: hfim-sim-rtl@0.8.0`, `sdk: "hfim-sdk>=1.6,<2"` |

`hfim init nezha-c906` selects `hfim-template-nezha-c906-qemu`. To use your own template, pass its Git URL or local checkout to `hfim init`.

### Simulator manifests

A campaign names its simulator as `simulator: <name>@<version>`, for example `hfim-sim-gem5@23.9.0`. HFIM resolves the reference to the package's `manifest.yaml` and checks the manifest's `core:` range against its own version.

Lookup order:

1. `simulator_manifest: <path>` in the campaign file.
2. `$HFIM_SIM_<NAME>`, a native install root that contains `manifest.yaml` (for example `HFIM_SIM_QEMU`).
3. `$HFIM_HOME/simulators/<name>/<version>/manifest.yaml`, the registry `hfim sim install` writes. `HFIM_HOME` defaults to `~/.hfim`.

| Manifest key | Meaning |
|---|---|
| `name`, `version` | the reference a campaign uses |
| `core` | HFIM versions the package works with |
| `backends` | `qemu`, or `gem5` and `gem5-ruby`, or `rtl` |
| `sdk.build_target` | what the SDK must produce: `qemu-bare` or `gem5-se` |
| `runtime.docker` | image name and paths inside the image |
| `runtime.docker.prebuilt` | the registry image an install downloads instead of building, pinned by digest ([Prebuilt images](extensions.md#prebuilt-images)) |
| `runtime.native` | `install.sh` and paths under `${HFIM_SIM_QEMU}`, `${HFIM_SIM_GEM5}` or `${HFIM_SIM_RTL}` |
| `runtime.docker.tools.objdump` (QEMU) | One executable path for `auto_registers`. Keep this scalar for older clients. A RISC-V cross tool serves RISC-V only. |
| `runtime.docker.tools.objdump_by_arch` (QEMU) | Optional map such as `{riscv64: /usr/bin/riscv64-unknown-elf-objdump, aarch64: /usr/bin/aarch64-linux-gnu-objdump}`. From 1.27.0 HFIM first looks up the ELF architecture, then falls back to a compatible `objdump`. If neither works, list `target_registers` explicitly. |
| `plugin_features` (QEMU) | arguments the bundled icount plugin understands |
| `qemu_patches` (QEMU) | fixes the build carries; a board that needs one lists it under `emulation.requires_qemu_patches` |
| `configs` (gem5) | `fim_golden.py`, `fim_inject.py`, `fim_inject_ruby.py` |
| `archs` (RTL) | one design per `arch`: its board, RAM, exit device and `targets.json`; `cache_trace` on openC906 |
| `batch`, `read_trace`, `checkpoints`, `memory_faults` (RTL) | what the testbench takes ([RTL backend](../backends/rtl.md)); a core that does not read a key does without it |
| `env` | variables set for the simulator process, for example `LD_LIBRARY_PATH` for DRAMsim3 |

`HFIM_RUNTIME` selects the form: `docker` on a laptop, `native` on a Server. A package that ships a docker form and no native one runs in docker on a Server too: `HFIM_RUNTIME=native` then gives way to the next rule (the campaign's `runtime:` key, then the package). A campaign that asks for `runtime: native` on such a package is refused.

### SDK build targets

| Target | Output | Startup code | Toolchain (riscv64) |
|---|---|---|---|
| `qemu-bare` | freestanding ELF | from the template (`startup/<arch>/start.S`, `link.ld`) | `riscv64-unknown-elf-gcc` |
| `gem5-se` | static Linux user-space ELF | none; gem5 emulates syscalls | `riscv64-linux-gnu-gcc` |

The contract a benchmark compiles against is `include/hfim.h` with the symbols `fim_init` and `fim_exit`.

## Campaign pipeline

```mermaid
flowchart TB
  cfg["campaigns/#lt;c#gt;.yaml<br/>+ benchmark ELF"]
  gold["golden run<br/>no fault"]
  gdir["golden/#lt;benchmark#gt;/#lt;record key#gt;/<br/>trace.json, observable_state.json"]
  fl["faultlist.json"]
  inj["injection runs 1..N<br/>one simulator process each"]
  st["per-run state<br/>exit code, console, observed values"]
  cls["classifier"]
  out["injections.csv<br/>results.txt"]

  cfg -- "ELF, execution setup" --> gold
  gold -- "window icounts, per-PC hits, observables" --> gdir
  cfg -- "seed, targets, num_injections" --> fl
  gdir -- "injection window" --> fl
  fl -- "one fault spec per run" --> inj
  inj -- "captured at fim_exit or limit" --> st
  st -- "observed state" --> cls
  gdir -- "golden state" --> cls
  cls -- "one outcome per row" --> out
```

1. `hfim run` resolves the campaign file once: it fills what the file leaves unset from the files it includes (`fim/core/configuration/includes.py`), then validates every key (`fim/core/configuration/resolver.py`).
2. `hfim prepare` asks the staleness service which artifacts are missing or stale, then builds the ELF, measures the golden run and takes the checkpoint as needed. See [Golden staleness](#golden-staleness).
3. The golden run records `fim_init_icount`, `fim_exit_icount`, the total instruction count, the per-PC hit histogram inside the window, the console output and the observable variables.
4. `SeededPRNG(seed)` draws one fault spec per injection: target, bit or mask, and the injection point inside the golden window (`fim/campaigns/faultlist_builder.py`). The list is written to `faultlist.json`.
5. Each injection starts a fresh simulator process, stops it at the injection point, writes the fault and resumes to `fim_exit`, a crash or a limit.
6. The classifier compares each run with the golden run and assigns one outcome (`fim/analysis/classifier.py`).
7. The campaign writes `injections.csv`, `results.txt`, `metadata.json` and `provenance.json` under `results/<campaign_id>/`.

On a Server the same steps run as Jobs: one Preparation Job runs `hfim prepare`, then one Injection Job per index runs `run_campaign --inject-index I`. A gem5 campaign runs as one Campaign Job. See [Server administration](server-administration.md#how-a-submission-runs).

### Golden directory

| File | Content |
|---|---|
| `input-record.json` | the Input Record; written last, so a directory without it is incomplete |
| `trace.json` | instruction counts and the window |
| `expected_output.txt` | console output of the golden run |
| `observable_state.json` | values of the observable variables at `fim_exit` |
| `initial_registers.json`, `final_registers.json` | register dumps |
| `checkpoints/<key>/` | checkpoints taken from this golden run |
| `envelopes/<key>/envelope.json` | the stack envelope (`stack_sp_min`, `stack_sp_initial`) of a `.stack-live` campaign in `icount` or `timer` mode, from an sp probe run of its own |

## QEMU injection

Each injection is a fresh QEMU process. QEMU starts stopped (`-S`) with a GDB stub (`-gdb tcp:<addr>:<port>`) and a QMP socket (`-qmp tcp:<addr>:<port>,server,wait=off`). HFIM drives GDB over GDB/MI and QEMU over QMP. When a checkpoint is configured the run restores it with `loadvm`, then reconnects GDB so its register cache is refreshed.

The `icount_breakpoint` TCG plugin (`plugins/icount_breakpoint.c` in hfim-sim-qemu) counts retired instructions deterministically under `-icount shift=0,align=off`.

| Plugin role | Arguments | What it does |
|---|---|---|
| count (golden run) | `output`, `fim_init_addr`, `fim_exit_addr` | writes `total_instructions`, `fim_init_icount`, `fim_exit_icount`, `window_hits` (per-PC histogram) and `num_vcpus` as JSON; the counts sum every vCPU, so a campaign in `icount` mode is refused when the golden's `num_vcpus` is above 1 |
| restrict counting | `instrument_lo`, `instrument_hi` | attaches the per-PC callback only to the program's code |
| icount trigger | `target_icount`, `trigger` | writes the trigger file at that instruction count and holds the vCPU |
| PC-hit trigger | `target_pc`, `target_pc_hits`, `trigger` | fires on the n-th execution of one PC, counted over every vCPU |
| early signal | `prearm_icount`, `prearm_file` | signals ahead of the target without stopping |
| hang cutoff | `hang_icount`, `hang_trigger` | past that count, writes the file, prints `HANG cutoff` and ends QEMU |

The trigger file says what fired: `instruction <n>`, `pc_hit <n>` or `fim_exit <n>`. The campaign polls it, pauses the VM over QMP, removes the file and writes the fault through GDB. Unknown plugin arguments are ignored.

With the `stop_witness` feature HFIM asks the plugin for a witness (`witness=<trigger>.witness`), a file the plugin opens when QEMU starts and keeps open, so a record cannot fail later on the directory or the name; a witness it cannot open stops QEMU from starting. The plugin records `fired` before writing the trigger, then `released` when the campaign released its 2 s hold in time or `expired` when the hold ran out, and `overshot <n>` when an instruction after the one that fired started before the pause took effect. For a PC-hit trigger the target-PC callback stays armed after the trigger, and `overshot pc_hit <n>` records the next hit of the PC after the drawn one, on any vCPU, since the hit count spans them all (a vCPU that fires and parks while another takes the later hits is caught too): the pause came after the hit, and HFIM refuses that stop with precise stops on or off. The campaign reads the witness before writing the fault and accepts the stop only on `fired` and `released` with neither of the others: a missing witness, a missing record, or a `WITNESS write failed` line on the plugin log is an unverified stop and the row an `infrastructure_failure`, never a stop taken on trust. With precise stops on (one instruction per translation block, the default) `expired` or `overshot` means the machine is not at the drawn instant: the stop is written to `infra_diagnostics/injection_<id>.txt` and the same fault runs again on a fresh boot, up to twice, before the row becomes `infrastructure_failure`. With precise stops off, an overshoot inside the block is the accepted trade and is only logged. A refused PC-hit stop is different: on a machine with several harts and no `-icount`, another hart can take hit K+1 while the hart that fired is held, so a plain retry meets the same race. That fault (same PC, K, hart, target and bit, same campaign clock) runs once more on gdb's ignore count instead, the path a hit instance below `PC_TRIGGER_MIN_HITS` always takes: every hit of the PC stops the whole machine, so the stop is on hit K+1 whichever hart takes it. It costs one machine stop per hit, and the arrival budget grows with K (`EXACT_STOP_SECONDS_PER_HIT`). The row records it in `stop_path` (`gdb_ignore_count`), and a stop the exact path cannot reach is an `infrastructure_failure`, never a redrawn fault. A firmware boot keeps the plain retry: there gdb counts from reset, not from `fim_init`.

With the `pc_hit_count` feature as well, a PC-hit stop is counted instead (`stop_path` `pc_hit_counted`). HFIM fires the plugin `PC_HIT_COUNT_MARGIN` (16) hits before the drawn hit K and passes `target_pc_last=K`. The plugin then records `hit pc_hit <n>` for every later hit up to K, on any vCPU, and `overshot pc_hit <K+1>` for the hit past it. While it holds the vCPU that fired, a vCPU that takes a later hit waits in its callback until the hold ends, so at the pause the other harts have taken at most one hit each: measured on the two-hart loop it was exactly `harts - 1` hits past the fire in 60 of 60 runs (1, 2 and 4 harts), against 1 to 7914 with that wait removed. At the pause HFIM reads the exact count c from the witness. If c is K and the stopped PC is the target, the pause is the stop. Otherwise gdb counts the K - c hits that remain on a breakpoint, one fewer when the thread it resumes sits on the target, since gdb steps that thread over a breakpoint at its own PC without reporting the hit. At the injection stop HFIM reads the witness again and injects only on K hits, no overshoot, the window still open and the PC on the target.

The hits count only inside the golden's half-open window `[fim_init, fim_exit)`. The plugin registers the `fim_init` and `fim_exit` callbacks before the target's, so a target at `fim_init`'s own first instruction counts its first visit, as the golden histogram does. `fim_exit` closes the count on every vCPU before it records anything or waits on the campaign, in the same atomic step that reads the final count: another vCPU's hit is counted before it or not at all, so `fired fim_exit <n>` and `closed pc_hit <n>` carry the final count and nothing is counted while the hart in `fim_exit` is held. When `fim_exit` comes after the trigger fired, the plugin records `closed pc_hit <n>` and stops counting, and HFIM refuses any stop with that record, at the pause and again at the injection stop, on a counted stop and on a trigger that fires on K itself (a firmware boot) alike. gdb's part of the count, and gdb's full count, also stops at `fim_exit` on every board except a firmware boot, so a target the program runs again while it shuts down is never taken for the drawn hit.

The early fire holds the machine before hit K, so a guest that reads a clock can take another path than in the golden, and the drawn hit may not come inside the window. Such a fault is pinned once the plugin has fired on a hit for it, early or on K (read from the trigger file and from any line of the witness), or once any stop for it was refused. A refusal or a miss on it (the program ending before hit K, the window closing) runs the same fault again: first with the plugin firing on K itself (`stop_path` `pc_hit_at_k`, with no early hold), then on `gdb_ignore_count`. Past that the row is an `infrastructure_failure`, never another PC or hit. A miss before the plugin fired at all is main's miss and still draws another point. A firmware boot does not use the counted path: there a refused stop boots the same fault again (twice), and a miss after the plugin fired on K (a board without an exit device, whose arrival stops at `fim_exit`) is an `infrastructure_failure`; main redrew it.

Without `pc_hit_count`, a target at `fim_init`'s own address is counted by gdb from `fim_init` (an older plugin counts it from its second visit); with it, the plugin counts it, also on a firmware boot, where it fires on K itself. On a firmware boot gdb counts from reset, and a loader that starts on the target has that first hit pending when gdb attaches: gdb would step over it unreported. It is counted as a window hit only when the loader starts on `fim_init` itself, where the window opens; a visit to the target before `fim_init` (an entry or reset vector that the program passes again later) is outside the window, as in the golden, and stays uncounted. When a witness was requested, the final stop reads it again in full: a witness that cannot be read, a missing record, a closed window or a record the plugin could not write is no evidence for the stop, which is refused as unverified and becomes `infrastructure_failure`. A pause that lands with the hart on the target itself (a loop head at the end of a block) is now the injection stop: hit K is done and K+1 is next. A breakpoint set there was stepped over uncounted and stopped a hit late (s0 12001 for hit 12000 in `tests/test_round7_evidence.py`). A package whose plugin lacks the feature is not asked for a witness and gets a warning at setup, since its stops cannot be checked.

HFIM launches QEMU with `-d plugin`, so the plugin's messages reach QEMU's stderr, which the run keeps. QEMU keeps only the last `-d` it is given, so a `-d` in the campaign's `qemu_args` is extended with `plugin` rather than replacing it. HFIM reads `qemu_args` the way QEMU does (`fim/core/qemu_options.py`): an option counts with one or two leading dashes (`-D` and `--D`), the value of an option is the next argument, and the last occurrence wins. Every check HFIM makes on `qemu_args` (the log mask, the log file, the cutoff check and the campaign's own `-icount`) goes through it. A campaign that names its own log file (`-D <file>` or `--D <file>`) gets its arguments unchanged: the plugin's messages would go to that file, which can be the guest's output (`-D /dev/stdout` put them in the UART), and HFIM does not read it as evidence (workers can share it, QEMU expands a `%d` in its name, and under Docker it can be private to the container). With such a `-D` and no witness, the marker file is the only cutoff signal HFIM can read, so QEMU does not start unless the marker's directory exists and is writable; the row is an `infrastructure_failure`. A hang cutoff counts when its marker file exists, when this launch's stderr carries the `HANG cutoff` line (the plugin prints it there too), or when this launch's witness has the plugin's `hang <n>` record, so a marker the plugin could not write does not turn the cutoff into a clean exit and another launch's cutoff is never taken for this one's. The plugin takes only a missing trigger file as a release; any other error checking it (EACCES on its directory) leaves `unverified` in the witness and no release. In the Docker form HFIM asks for the witness only when the image's own manifest (`/opt/qemu/manifest.yaml`) lists `stop_witness`, since a prebuilt image can carry an older plugin than the package checkout. It resolves the tag to its image ID at every setup, reads the manifest of that ID, and runs QEMU and GDB from the same ID, so a tag moved to another image is read again.

GDB answers a resume with a result record. HFIM sends every `-exec-continue` with an MI token and takes only the result carrying that token as the answer, so a late `^running` for an earlier fire-and-forget continue, read in the same batch, cannot hide a `^error` for this one, and a reply without the token acknowledges nothing. A `^error` with the token, also one after `^running` while the stop or the plugin trigger is awaited (a breakpoint GDB could not insert), is an `infrastructure_failure`, never a guest timeout.

After an injection a stop counts as the run's only when something asked for it: the state capture breakpoint (GDB's `bkptno`; on a firmware boot, where the `-thread-info` poll says `breakpoint-hit` for any machine at rest, a thread at its address), a completion or crash pattern on the console, or the machine being gone. Any other stop (`signal-received`, another breakpoint, a `*stopped` with no reason) is an `infrastructure_failure` that names the reason, the signal and the PC. When the machine is gone and QEMU gives no exit status in 15 s, GDB's records decide: both a program's end and a lost connection start with `=thread-exited`, but only the end has an exit code. A lost connection is `crash`; an end whose status never came is an `infrastructure_failure`. The hang cutoff's marker comes before both.

QEMU's stdout (the guest's console) and stderr are read by one thread each, a line at a time; a last line with no newline is kept when the reading ends. The reading does not wait for EOF: a process that inherited the pipes can hold them open long after QEMU has gone. Once QEMU is reaped, everything it wrote is already in the pipes, so the readers take what is there and stop. A run reads its final console output only after that; if a reader could not finish, the row is an `infrastructure_failure` rather than a shorter output classified as the program's.

| `injection_mode` | Stop mechanism |
|---|---|
| `icount` (default) | plugin `target_icount` |
| `breakpoint` | GDB breakpoint on a PC drawn from `window_hits`, stopping on hit K; large K uses the plugin `target_pc_hits` |
| `timer` | wall-clock delay of `instruction count x timer_scale_factor` (default 0.00001 s) |
| `stepi` | GDB single-step up to `max_instructions` |

Register writes go through GDB/MI. RISC-V float registers are read and written as raw 64-bit patterns with `-data-write-register-values x <regnum> "0x<hex>"`; register numbers come from `-data-list-register-names`. The bit arithmetic for every fault model lives in `fim/core/fault_models.py`, shared by all backends.

On a multicore board QEMU runs with `-smp N`. The fault goes to one hart, selected through the GDB thread of that hart.

### QEMU and GDB constants

| Constant | Value | Source |
|---|---|---|
| `QMP_CONNECT_TIMEOUT` | 5.0 s | `fim/core/qemu_controller.py` |
| `QMP_COMMAND_TIMEOUT` | 10.0 s | `fim/core/qemu_controller.py` |
| `QEMU_START_TIMEOUT` | 5.0 s | `fim/core/qemu_controller.py` |
| default GDB port, QMP port | 1234, 4444 | `fim/core/qemu_controller.py` |
| `CONNECT_TIMEOUT` (GDB) | 10.0 s | `fim/core/gdb_controller.py` |
| `COMMAND_TIMEOUT` (GDB) | 5.0 s | `fim/core/gdb_controller.py` |
| `MAX_RETRIES` (GDB) | 3 | `fim/core/gdb_controller.py` |

### Exit device

On the QEMU `virt` machine a 32-bit write to `0x100000` (`sifive_test`) ends QEMU.

| Written | QEMU exit code | Written by |
|---|---|---|
| `0x5555` | 0 | `fim_exit(0)` |
| `0x3333` | 1 | `fim_exit(1)` |
| `n` | `(n >> 1) & 0x7f` | other values |

A board whose `board.yaml` declares `emulation.exit_device: none` has no such device. There `fim_exit` loops, the run ends at a breakpoint on it and the exit code is read from `a0`.

## gem5 injection

gem5 has no external debugger path. The injector is a SimObject, `FIMController`, compiled into `gem5.opt` from `hfim-sim-gem5/integration/simobjects-fim/fim/`. Each injection is a new gem5 process started with `fim_inject.py` (or `fim_inject_ruby.py`), which receives the fault as arguments (`--fault-type`, `--fault-target`, `--fault-mask`, `--inject-at-instr`, `--fault-model`, `--fault-persistence`).

`FIMController` is a sibling of `system.cpu`, not a child. It reaches its targets through the `cpu`, `target_cache`, `memory` and `ruby_system` parameters, and listens on two CPU probe points.

| Probe | Fires | FIMController action |
|---|---|---|
| `RetiredInsts` | every committed instruction | counts; at `inject_at_instruction` calls `injectFault()`. Installed only when `enabled=true` |
| `RetiredInstsPC` | every committed instruction, with its PC | records the instruction count at `fim_init_addr` and `fim_exit_addr`. Installed in golden runs too |

Sequence of one injection:

1. gem5 restores the golden checkpoint when one exists.
2. `onInstCommit()` counts committed instructions.
3. At the target count `injectFault()` dispatches on `fault_type` to `injectRegisterFault`, `injectMemoryFault`, `injectCacheFault`, `injectDramFault`, `injectUltraFault`, `injectNvmTags` or `injectRubyControllerFault`.
4. The method reads the original value, applies the mask through `applyFaultModel()` and writes it back. A `permanent` fault is reapplied by `reapplyPermanentFault()`.
5. `writeReport()` writes `injection_report.json`. No later trigger fires.
6. At the exit callback `dumpState()` writes `state_dump.json` with the observable variables and registers.

A memory fault is a read-modify-write of `faultSize` bytes (`--fault-size`, the campaign's `memory_access_size`), little-endian, at the named address or, for the random fallback, at a word aligned to that size inside the memory range. The report states `fault_size`, the address written and the values before and after; `fim.core.injection_integrity.report_rejection` checks them against the pending fault, and a disagreement makes the row `infrastructure_failure`. Without `--fault-size` the injector keeps its legacy widths (8 bytes at a named address, 1 byte for the fallback) and reports none, which the core refuses. Cache-data faults are one-byte read-modify-write; the faultlist caps them at 8 bits.

### Two binaries

A Ruby coherence protocol is generated C++ fixed at build time, so the package builds two binaries.

| Binary | Manifest backend | Protocol | Used for |
|---|---|---|---|
| `gem5/build/RISCV/gem5.opt` | `gem5` | classic caches | registers, memory, caches, ECC, DRAM, NVMain, pipeline structures |
| `gem5/build/RISCV_MESI_Two_Level/gem5.opt` | `gem5-ruby` | `MESI_Two_Level` | `ruby_mshr`, `ruby_tbe`, `ruby_directory`, `ruby_message_buffer` |

HFIM selects the Ruby binary and `fim_inject_ruby.py` when `simulator_backend: gem5-ruby` is set or the fault target starts with `ruby_`. Otherwise it uses the classic binary.

| CPU model | Caches | Notes |
|---|---|---|
| `AtomicSimpleCPU` | none | register and memory campaigns |
| `TimingSimpleCPU` | L1I, L1D, L2 | cache, tag and ECC targets |
| `DerivO3CPU` | L1I, L1D, L2 | adds `phys_reg`, `rename_map`, `rob`, `lsq` |

On `DerivO3CPU` a `register` fault writes the thread context out of band and gem5 aborts in `Commit::commitInsts()` (assertion on `noSquashFromTC` and `trapPending`). Use `phys_reg` on O3: it writes the physical register file that the architectural register maps to.

### Building gem5

```sh
cd hfim-sim-gem5
./build.sh                  # Docker image hfim-sim-gem5:<version>, both binaries
./install.sh -j8 all        # native build in place, needs gem5's build dependencies
export HFIM_SIM_GEM5=$PWD
```

| Fact | Reason |
|---|---|
| `bitflip=1` is mandatory | it defines `TU_DORTMUND=1`; `src/mem/mem_ctrl.hh` guards the `tracer` member behind it and `mem_ctrl.cc` does not compile without it |
| `EXTRAS=<repo>/integration/simobjects-fim/fim:<repo>/nvmain` | gem5's mechanism for external SimObjects; scons compiles the `SConscript` of each path into the binary |
| build and run in `ghcr.io/gem5/ubuntu-22.04_all-dependencies:v23-0` | the binary links `libpython3.10`; a different runtime libpython segfaults at teardown and loses `state_dump.json` |
| DRAMsim3 is cloned into `gem5/ext/dramsim3/DRAMsim3` at commit `2981759` | `install.sh` builds `libdramsim3.so`; the manifest puts it on `LD_LIBRARY_PATH` |

On Apple Silicon the amd64 image runs under emulation.

### Vendored sources

`hfim-sim-gem5/gem5/` and `hfim-sim-gem5/nvmain/` are flattened snapshots of unmaintained upstream forks. `VENDOR_README.md` in the package holds the refresh procedure.

| Directory | Upstream | Pinned commit |
|---|---|---|
| `gem5/` | `OMA-NVM/nv-gem5` (gem5 v23.0) | `af00e94a` |
| `nvmain/` | `OMA-NVM/nv-NVmain` (NVMain 2.0) | `05b0e36` |

Edits on top of upstream, made directly in the vendored source:

| File | Edit | Needed by |
|---|---|---|
| `gem5/src/mem/mem_ctrl.cc` | null guards on the `tracer` path, and `parseConfigFile` only with a config path | every campaign that does not configure NVMain; without them gem5 segfaults at tick 0 |
| `gem5/src/mem/cache/base.hh` | public `BaseTags* getTags()` | `injectCacheFault` iterates valid cache blocks |
| `gem5/src/cpu/o3/cpu.hh` | forward declaration `class UltraInjector;` | pipeline targets reach private O3 state |
| `gem5/src/mem/ruby/system/RubySystem.hh` | public `getControllers()` | `injectRubyControllerFault` walks the Ruby controllers and calls their `functionalRead`/`functionalWrite` |

## Hardware injection

The hardware backend (`fim/core/hardware_simulator.py`) drives a physical board behind a GDB server. One run:

1. Reset the board, load the ELF, place every hart of the cluster at the entry point.
2. Run to `fim_init`, then wait a time drawn from the golden window.
3. Halt, check that every hart is stopped, write the fault on the target hart.
4. Resume to `fim_exit` or the timeout, then read the exit code, the observables and the console.

Board specifics live in the `hardware:` section of `board.yaml` (`fim/core/hardware_spec.py`) and in the probe package manifest. The backend names no board or probe. See [Hardware backend](../backends/hardware.md).

## Golden staleness

The staleness service (`fim/core/artifacts/staleness.py`) decides whether a Build, a Golden, a Checkpoint or an Envelope still matches its inputs. Every entry point that injects calls it before the first injection (`fim/campaigns/golden_gate.py`).

Each artifact has an Input Record: a list of fingerprints (category, name, value). The Record Key is the hash of that list, and names the artifact directory.

| Record | Fingerprints | Parent |
|---|---|---|
| Build | benchmark sources, shared sources, toolchain identity, build command, build target, `program` settings, `OPTFLAG` | none |
| Golden | ELF and firmware content, `execution_setup` settings, the content of the files `golden_config`, `inject_config`, `dramsim3_ini` and `nvmain_config` name, whether `guest_uart_serial` is set, board properties, simulator install (on hardware, the probe package and the injection point of a pc trigger), measurement version (`MEASUREMENT_VERSION` in `fim/core/artifacts/records.py`, 5 since gem5 golden runs record the bytes of each guest output stream) | Build key |
| Checkpoint | `checkpoint` settings | Golden key |
| Envelope | the stack envelope method and `ENVELOPE_VERSION` | Golden key |

Every campaign key belongs to one group (`fim/core/artifacts/classification.py`):

| Group | A change reaches | Example keys |
|---|---|---|
| `program` | Build, and through it everything after | `arch`, `benchmark`, `build_optflag`, `build_runtime` |
| `build_output` | Golden, by file content, never by path | `elf_path`, `firmware_path` |
| `execution_setup` | Golden | `board`, `simulator`, `injection_mode`, `cpu_model`, `cache_config`, `observable_outputs` |
| `checkpoint` | Checkpoint only | `checkpoint`, `checkpoint_locations` |
| `injection_plan` | the campaign result only | `seed`, `num_injections`, `fault`, `target_registers`, `fault_model` |
| `neutral` | nothing; listed in provenance | `campaign_label`, `num_workers`, `gdb_port`, `log_level` |

A key outside the table counts as `execution_setup`, so an unclassified key measures the golden run again. `tests/artifacts/test_classification.py` fails on any accepted key without an entry.

A golden directory is `golden/<benchmark>/<record key>/`. It is written into a temporary directory, its `input-record.json` is written last, and the directory is renamed into place. A published golden is never rewritten. A checkpoint lives in `golden/<benchmark>/<golden key>/checkpoints/<key>/` and a stack envelope in `golden/<benchmark>/<golden key>/envelopes/<key>/`. The envelope is a child of the Golden, not part of its key: every campaign of one binary and execution setup, `.stack-live` or not, binds the same Golden, which `hfim sampling combine` requires.

| Verdict | Meaning | Action |
|---|---|---|
| `fresh` | a Record with the needed key exists | reuse it |
| `missing` | no artifact with that key | `hfim prepare` makes it |
| `stale` | an older artifact exists with other inputs | the verdict names each differing input; the campaign refuses unless `--allow-stale`, which provenance records |
| `legacy` | the directory has no Input Record | measured again |

## Classification

`OutcomeClassifier.classify()` (`fim/analysis/classifier.py`) applies these rules in order and stops at the first match:

1. The integrity check rejected the injection (another instruction or another mask than the row's, `fim/core/injection_integrity.py`): `infrastructure_failure`.
2. An infrastructure marker in the error message (`failed to start qemu`, `exited immediately`, `failed to connect gdb`, `infrastructure failure`): `infrastructure_failure`. The fault was not written or the run cannot be judged, so nothing the run printed counts, not even a crash report.
3. A `crash_patterns` string in the console output: `crash`. A halted operating system then runs into the time limit, so this comes before the timeout.
4. The run timed out: `timeout`.
5. The controller's crash verdict, or, for a run that did not complete, an exit code above 1 or an error message: `crash`.
6. Exit code 1, or `detection_string` in the output: `detected`.
7. With `observable_outputs` configured: compare the observed state with `observable_state.json`. Equal is `masked`, different is `sdc`. No observed state is `crash` when the output carries a simulator abort signature, else `infrastructure_failure`. A comparison that raises is `infrastructure_failure`.
8. Without observable state: compare the console output with `expected_output.txt`. Equal is `masked`, different is `sdc`. No golden output is `unknown`. A run with no guest output of its own, or whose output was not recorded the way the golden's was, is `infrastructure_failure`.

A row whose run raised an exception before it had an injection record (`target_type` `error`) is `infrastructure_failure` without reaching these rules.

When observable state is configured it is authoritative; the console is not consulted.

The crash verdict is made once, by `decide_crash()`, for every backend:

| Rule | Result |
|---|---|
| timed out | not a crash |
| `panic`, `abort`, `fatal`, `segfault`, `segmentation fault`, `page table fault` in the exit cause or error | crash |
| infrastructure marker | not a crash |
| run completed (stats and injection report present) | not a crash, whatever the exit code |
| exit code above 1 | crash |
| no exit code and an error message | crash |

A completed gem5 run exits non-zero from a teardown segfault in `Py_FinalizeEx`; rule 5 keeps that from counting as a crash.

Simulator abort signatures (rule 7): `program aborted at tick`, `panic:`, `fatal:`, ``Assertion ` ``, `segmentation fault`, `--- BEGIN LIBC BACKTRACE ---`, `QEMU: Terminated`.

Outcomes beyond the five in [Fault classification](../manual/fault-classification.md#outcomes), set by gem5 post-processing hooks:

| Outcome | Set by | Meaning |
|---|---|---|
| `infrastructure_failure` | classifier | the fault was never written or the result cannot be read |
| `unknown` | classifier | no golden output and no observable state |
| `stuck_after_wear` | `override_outcome_for_endurance` | NVMain endurance limit turned a cell stuck |
| `latent_clean`, `latent_dirty` | `override_outcome_for_cache_ecc` | faulty cache line evicted before it was read, clean or written back, with the output right |
| `ecc_false_correct` | `override_outcome_for_cache_ecc` | a check-bit fault made the decoder miscorrect a data bit |
| `tag_false_miss`, `tag_false_hit`, `tag_latent` | `override_outcome_for_tag_parity` | effect of a tag-array fault |

`infrastructure_failure` and `unknown` describe the framework, not the chip. Summaries count them in the total so the denominator matches the runs made.

## Reproducibility

| Mechanism | Where | Guarantees |
|---|---|---|
| seed | `seed:` in the campaign, `SeededPRNG` (`fim/utils/prng.py`) wrapping `random.Random(seed)` | same seed, same golden and same keys give the same `faultlist.json` |
| faultlist replay | `faultlist_csv:` naming a CSV in injections.csv format | runs those faults instead of drawing; `seed` and `num_injections` become advisory |
| Input Records | `golden/<benchmark>/<key>/input-record.json` | the golden run was measured from these exact inputs |
| provenance | `results/<campaign_id>/provenance.json` | input hashes, toolchain, parameters, environment, outputs and the Records of every artifact used |
| manifest hash | `integrity.manifest_hash` in `provenance.json` | SHA-256 of the canonical JSON of the manifest; same hash means same inputs, toolchain and parameters |

`faultlist_csv` reads the `provenance.json` beside the CSV to find the Build the faults were drawn from. A replay against a different Build refuses, because its PCs and hit counts may not exist in the running Build; `--allow-stale` replays it and provenance records the mismatch. A CSV with no `provenance.json` beside it is replayed unchecked, with a warning.

`python3 -m fim.scripts.verify_provenance <campaign_id> [--results-dir results]` checks the recorded inputs, toolchain binaries and output files of a campaign against their current state.

Two runs with the same manifest hash and different results indicate non-determinism in a simulator or in the framework. QEMU under `-smp` above 1 is such a case: see [Known limitations](#known-limitations).

## Known limitations

| Limitation | Consequence | Instead |
|---|---|---|
| No correlation with silicon | simulator SDC rates are not calibrated against beam tests | report results as "in a QEMU or gem5 simulation of the board" |
| McPAT power is a generic model | `total_power_W` underestimates silicon power | each row carries `power_model_note`; the value is not corrected |
| QEMU models no caches, pipeline or memory controller | cache and microarchitectural targets are rejected on QEMU | use gem5 |
| QEMU multicore is not a bit-exact replay | `-icount` is a global budget and record/replay is single-vCPU | fault on one hart works; repeat runs can differ |
| serial-feeder benchmarks have an unstable instruction count | `icount` points drift between runs | `injection_mode: breakpoint` |
| one fault event per run | two distinct events in one run are not modelled | `multi_bit_count` for adjacent bits; `fault_persistence: permanent` for a stuck fault |
| gem5 syscall-emulation runs in user mode | no CSRs, no `mhartid`, no `wfi`; secondary harts start only through `clone()` | use QEMU for machine-mode code |
| `register` on `DerivO3CPU` aborts gem5 | the run is classified `crash` | `phys_reg` |
| gem5 Ruby needs a physical address | `ruby_target_addr` is translated through the page table | results of hfim-sim-gem5 23.0.1 Ruby campaigns are not comparable with 23.0.2 |
| no interconnect (Garnet) faults | router buffers, virtual channels and credits are unreachable | none |
| NVMain ECP is not wired | `ECP.cpp` in nv-NVmain has no caller | none |
| gem5 is RISC-V only in this package | other architectures need QEMU | none |
| AArch64 exit through PSCI `SYSTEM_OFF` | QEMU exits 0. HFIM reads the signed argument from `x0` at entry to `fim_exit`, even without observables. Code 1 means detected. Codes other than 0 and 1 mean crash. | Keep the `fim_exit` symbol in the ELF. Without it, use `detection_string`. |
| Server workers run gem5 as one Job per campaign | gem5 injections of one campaign do not spread over the fleet | locally, `num_workers` above 1 runs gem5 injections in a process pool |


### Raspberry Pi 5 McPAT profile

Use `fim/configs/mcpat/raspberry_pi_5.xml` with gem5 McPAT 0.8 and a four-core
Arm O3 trace at 2.4 GHz. It models the CPU cluster, 64 KiB instruction and data
caches per core, and four 512 KiB private L2 caches. The system result includes
all four cores. The component CSV fields report the first core, data cache and L2.

McPAT 0.8 supports a minimum technology node of 22 nm. The output identifies
the 22 nm proxy in `power_model`. Runtime dynamic power excludes leakage,
the shared L3, DRAM, GPU and peripherals. Unavailable activity counters
contribute zero. Use the result for model comparisons; physical BCM2712 power
and area require calibration. [BCM2712 specifications](https://www.raspberrypi.com/documentation/computers/processors.html#bcm2712)
