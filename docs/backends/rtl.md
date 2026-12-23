# RTL backend

On the RTL backend HFIM runs your program on the CPU design itself: the Verilog of the core, compiled to a cycle-accurate model by [Verilator](https://www.veripool.org/verilator/). A fault is one bit of one state element of the design (a flip-flop, or a word of the register file), or bits of a word of the RAM the testbench gives the core, at one clock cycle. As on every backend, each run applies one fault and HFIM compares the run with a fault-free golden run of the same program, so every fault gets its own verdict.

The simulator package `hfim-sim-rtl` has [PicoRV32](https://github.com/YosysHQ/picorv32), a small RV32I core, from 0.4.0 [openC906](https://github.com/T-Head-Semi/openc906), T-Head's RV64GC C906 ([openC906](#openc906)), and from 0.9.0 `rocket4`, four [Rocket](https://github.com/chipsalliance/rocket-chip) cores on one clock ([Several cores](#several-cores-rocket4)). A campaign's `arch` picks the design: `riscv32` (also when the campaign states no `arch`) is PicoRV32, `riscv64` is openC906; its board must be the one the package names for that arch. rocket4 is riscv64 too, so its board picks it (board `hfim-rtl-rocket4`). The package has two forms with the same testbenches and the same target lists: a Docker image with the verilated core and HFIM's testbench, and a native install that builds Verilator and the testbench on the host, without root. A Server account runs the native form.

## How a fault is injected

Each injection is one run of the testbench, `hfim-rtl-picorv32` (`hfim-rtl-c906` for openC906), from reset, or from hfim-sim-rtl 0.4.0 from the golden's last checkpoint before the fault ([Checkpoints and early stop](#checkpoints-and-early-stop)). From hfim-sim-rtl 0.3.0 (its manifest says `batch: true`) HFIM keeps one testbench per worker for the whole campaign and sends it one fault after another on its standard input; for each fault the testbench builds the design's model anew, loads the ELF again and answers with the line a testbench of its own would print, so every row is the one a separate run gives. With 0.2.0 every injection is a testbench of its own. In the docker form a testbench runs in a container (`docker run --rm`, named `hfim_rtl_<run>_<n>`, where `<run>` is random per HFIM process and is also the container's `org.hfim.rtl.run` label; in a Server Job `hfim_rtl_<run>_<job>_<n>`, with the Job's id). The container runs the image by the id its tag had when the campaign started, recorded as `image_id` in the golden's `trace.json` and in `rtl_targets.json`, so a tag moved to another image during a campaign changes nothing that runs; a later setup of the same campaign that finds the tag moved refuses to go on. The ELF reaches the container on its standard input, so no file of the machine that runs HFIM is mounted, and a worker that itself runs in a container with the host's Docker socket works the same. In the native form it is a process of the native install that reads the ELF where it is. The testbench loads the ELF into the design's RAM, releases reset and clocks the core. Cycle 0 is the first rising edge with reset released.

HFIM passes the fault as a target, a bit, a cycle and a model (a memory fault as an address, its size, its bits, a cycle and a model, [Memory](#memory)). Right after the rising edge of that cycle the testbench reads the target through VPI (Verilog Procedural Interface), writes it with the bit changed, and reads it back. When the program writes the exit device, the testbench reads the observable variables from RAM and prints one JSON line: how the run ended, the cycle, the bytes it read and the fault's value before and after the write.

HFIM checks the readback against its own fault arithmetic (`fim/core/fault_models.py`): a bit flip must XOR the bit, a stuck-at must clear or set it. A target that did not take the value, or a fault whose cycle the run never reached, is an `infrastructure_failure`, never `masked`: the run did not measure the fault it was asked for.

## What you need

1. Docker, or for the native form git, g++, make, autoconf, flex, bison, perl and python3.
2. `riscv64-unknown-elf-gcc`, to build the benchmark; for PicoRV32 with the `rv32i/ilp32` multilib (`riscv64-unknown-elf-gcc -print-multi-lib` lists it).
3. hfim-sdk 1.6 or later, which builds `--arch riscv32` and `--arch riscv64`.
4. The simulator package. In a campaign repository `hfim setup` (or the first `hfim run`) installs the version its template pins. Elsewhere:

```sh
hfim sim install rtl            # the newest release
hfim sim install rtl@0.8.0      # one version
hfim sim list
```

`rtl` is the short name of `hfim-sim-rtl`. The install clones the release's tag and registers the package. In the docker form a release whose manifest names a prebuilt image (every release tag from 0.1.0 does) downloads it as `hfim-sim-rtl:<version>`; `--from-source` builds the image instead (about three minutes: hfim-sim-rtl 0.4.1, no Docker cache, 8 jobs, local). With `HFIM_RUNTIME=native` the install builds the native form: Verilator 5.030 from source, the release in the image, and the testbenches with it, into `$HFIM_HOME/sim/hfim-sim-rtl/<version>` (about one minute for Verilator and PicoRV32: 0.2.0, local; openC906 adds about 105 s: 0.7.0, 8 jobs, local). Both forms give the same rows.

To build a checkout of your own (a changed testbench, another design, or a machine without access to GitHub), name it: `hfim sim install --path hfim-sim-rtl` from the directory that holds it. A checkout is always built, never downloaded. hfim 1.21.0 runs hfim-sim-rtl 0.4.0 from the golden's checkpoints (below), and runs 0.3.0 and 0.2.0 as hfim 1.20.0 does. hfim 1.20.0 runs hfim-sim-rtl 0.3.0 with one testbench per worker and pruned targets, and still runs 0.2.0, one testbench per injection; hfim 1.19.3 runs 0.3.0 one testbench per injection, without pruning. hfim 1.20.0 and 1.19.3 run 0.4.0's PicoRV32 as they run 0.3.0, every row from reset; openC906 needs hfim 1.21.0. hfim 1.22.0 runs the same packages and adds the `cycle`, `instret` and `masked_state` columns, `faultlist_qemu.csv`, the intervals of `results.txt` and the stuck-at draw from the window's start (below). hfim 1.23.0 has three fault families (`flop`, `register`, `memory`; [Fault families](#fault-families)); `fault: memory` needs hfim-sim-rtl 0.6.0, and `fault: register` on PicoRV32 too (its `cpuregs[N]` tagged `xN`). hfim 1.24.0 adds `cache_l1i` and `cache_l1d` on openC906 ([Caches](#caches)), with hfim-sim-rtl 0.7.0, which lists openC906's memories as targets and traces the golden's cache lines; it runs 0.6.0 as hfim 1.23.0 does. hfim 1.25.0 reads openC906's D-cache with hfim-sim-rtl 0.8.0: the golden's MHCR, the result read through the D-cache and `cache_l1d` with `cache_lines: valid` ([Caches](#caches)); with 0.7.0 it runs what keeps the D-cache off as hfim 1.24.0 does, and refuses `cache_l1d` with `cache_lines: valid` and a golden that turns the D-cache on.

## A campaign

The template [hfim-template-picorv32-baremetal-rtl](https://github.com/HI-REST/hfim-template-picorv32-baremetal-rtl) has the board, the startup code and three benchmarks. From the directory that holds the template and the hfim-sdk checkout:

```sh
cd hfim-template-picorv32-baremetal-rtl
hfim run campaigns/sum/register.yaml
```

It builds the benchmark, measures the golden run and draws 200 faults from seed 42. The campaign file:

```yaml
# campaigns/sum/register.yaml
include: sum.yaml                 # benchmark: sum, arch: riscv32, observable `result`

simulator_backend: rtl
seed: 42
num_injections: 200
num_workers: 1

fault: flop
target_elements: [all]            # every state element of the design
fault_model: single_bit_flip
injection_mode: icount            # the instant is a clock cycle
timeout: auto
output_dir: results
```

The template's `hfim.yaml` (0.5.0) pins `simulator: hfim-sim-rtl@0.6.0` and `core: ">=1.23.0,<2"`. The repository's `board.yaml` must name the board the package simulates, or no board at all:

```yaml
board:
  name: hfim-rtl-picorv32
  architecture: riscv32
cpu:
  cores: 1
```

The `hfim-rtl-picorv32` board has 128 KiB of RAM at `0x0`, where PicoRV32 resets, and the exit device that `fim_exit()` writes at `0x100000`. Every loaded segment of the ELF must lie in that RAM and the entry point must be `0x0`.

## Fault families

A campaign's `fault` (or `target_types`) is one of five families, each with the meaning it has on every backend that has it:

| `fault` | What it corrupts | Selected by | Row (`target_type`, `target_name`) |
|---|---|---|---|
| `flop` (RTL only) | one bit of a state element of the design | `target_elements`: `all`, names, register files, path globs ([Flip-flops](../manual/fault-targets/flops.md)) | `flop`, the element's name |
| `register` | one bit of an integer register x1 to x31, the state element the package tags with it | `target_registers`: `x1` to `x31` or ABI names ([Registers](../manual/fault-targets/registers.md#on-rtl)) | `register`, `xN` |
| `memory` | bits of an access of the testbench's RAM | the memory window of QEMU ([Memory](../manual/fault-targets/memory.md#on-rtl)) | `memory`, the address |
| `cache_l1i`, `cache_l1d` (openC906) | one bit of a word of the L1 cache's data array | `cache_lines`: `valid` (default) or `all`, as on gem5 ([Cache data](../manual/fault-targets/cache-data.md#on-rtl)) | `cache_l1i` or `cache_l1d`, the word (`<memory>[<index>]`) |

Every other fault target is refused at load with why and what reaches the same state, for example `fault: tlb is not on the RTL backend: the TLB (openC906's JTLB) is state of the design with no family of its own. Instead, the core's state is flip-flops: fault: flop with target_elements naming them (a name, a register file or a path glob such as '*x_lsu*').` On `register`, `all`, `pc`, `f0` to `f31` and a state element's name are refused with a message that points to `flop`. On QEMU, gem5, OVP and hardware `fault: flop` is refused: `fault: flop exists only on simulator_backend: rtl`.

Up to hfim 1.22, an RTL campaign was `target_types: [register]` with `target_registers` naming state elements, and its rows had `target_type` `register`. Such a campaign is `fault: flop` with the same list in `target_elements`; its draw is the same fault for fault (the reference campaigns of `sum` and `mmult` give the same rows but the `target_type` column, [Results](#results)), and a faultlist of such rows replays with `target_type` `flop`.

## Fault targets

| Target | Selected by | Bits |
|---|---|---|
| every state element | `target_elements: [all]` | every bit of each |
| a register file | `target_elements: [cpuregs]` | the 32 bits of each of its words |
| one element | `target_elements: [reg_pc, cpuregs[10], cpu_state]` | its width |
| elements by path | `target_elements: ["*x_aq_lsu_top*"]` | every bit of each |
| a memory of the design (openC906, hfim-sim-rtl 0.7.0) | `target_elements: ["*icache_tag_array*"]`, a name or a glob, never `all` | every bit of every word |
| integer registers | `fault: register`, `target_registers: [x1, a0]` | the width of the element that holds each |

The package lists the targets in `targets.json` in its image: every variable of the design assigned with a non-blocking assignment (a flip-flop, or a register-file word), minus registers that only exist for simulation (the disassembly strings, the `dbg_*` copies, the trace port) and `cpuregs[0]`, which the core reads as 0 and never writes. Combinational nets are not targets. On PicoRV32 there are 155 targets, `cpuregs[1]` to `cpuregs[31]` among them. The list is identified by its SHA-256 in each campaign's `rtl_targets.json`.

A seeded draw is uniform over every bit of the chosen targets but the pruned ones (below), so a 32-bit register is drawn 32 times as often as a 1-bit flag, and over every cycle from the first fetch of `fim_init` to the cycle before the exit write. The draw is also written as `faultlist.csv`, which a campaign replays with `faultlist_csv`.

### Pruned targets

Two kinds of target cannot change the outcome of a run, and a seeded draw leaves them out by default (hfim-sim-rtl 0.3.0 or later):

| Pruned | Why its faults are masked | Where it comes from |
|---|---|---|
| `dead_by_parameter` | no output the testbench reads depends on it with the build's parameters (`ENABLE_IRQ=0`, no PCPI) and port ties: the IRQ state and timer, the PCPI handshake, the compressed-ISA prefetch flags, the two-cycle ALU flags, flip-flops only debug code reads; 22 targets, 209 bits on PicoRV32 | `targets.json` tags them `"dead": "param"`, from Yosys (the package's `designs/picorv32/dead.txt`) |
| `never_read` | the golden run never reads it, and until a fault's element is read the run is the fault-free one: register-file words the program never names, `count_cycle` and `count_instr` when it never executes `rdcycle`/`rdinstr` | the golden's read trace (`trace.json` `rtl.read_trace`), so it depends on the program |

`include_pruned_targets` takes them back: `true` for both, or a list of `dead_by_parameter` and `never_read`. With `true` the draw is the one of hfim 1.19.3 and hfim-sim-rtl 0.2.0, fault for fault. Each campaign's `rtl_targets.json` names what it pruned and why (`pruned`), the golden's read trace, and the targets and bits it drew from (`drawn_from`, `bits`). A `faultlist_csv` is replayed as written, pruned targets included. A campaign whose chosen targets are all pruned is refused.

```yaml
include_pruned_targets: true          # draw every chosen target
include_pruned_targets: [never_read]  # leave out only the dead ones
```

Pruning changes what a campaign measures (the masked share drops), so an RTL campaign or golden of hfim 1.19.x is not reused (`RTL_MEASUREMENT_VERSION` 2). The rates of a pruned draw are over the bits it drew from; `results.txt` also gives them over every chosen bit ([Results](#results)).

## Checkpoints and early stop

From hfim 1.21.0 with hfim-sim-rtl 0.4.0 (its manifest says `checkpoints: true`), the golden run also takes checkpoints of its whole state: the design's (every variable of the verilated model, saved by Verilator's `--savable`) and the testbench's (the RAM, the cycle of the first fetch of `fim_init`, the MMIO result word). It keeps between 32 and 64 of them, evenly spaced (on `sum`, 54 at every 16th cycle), in `rtl_checkpoints.bin` beside the golden's `trace.json`, which names the file and its SHA-256 (`rtl.checkpoints`). The file is part of the Golden: it is published, snapshotted and reused with it, so a Server's Injection Job finds it where it finds `trace.json`, with no new mount; in the docker form it reaches the container on its standard input, after the ELF.

With `rtl_checkpoints: true` (the default) every row starts from the last checkpoint at or before its cycle instead of from reset: until then a faulty run is the golden. A bit flip then compares its state with the golden's at each of the next 16 checkpoints; at the first one where the whole state is equal (byte for byte, and the hash), the rest of the run would be the golden's, so the testbench stops there and reports the golden's end: the outcome, exit code, cycles and observables of the golden, and this fault's values before and after. That is the record the run to the end gives, column for column. A fault still different after 16 checkpoints runs to the end (latent), and so does every stuck-at fault (it keeps forcing its bit). Each row's evidence says where it started and whether it stopped early (`rtl_evidence/*.json`, `observed.checkpoint`).

`rtl_checkpoints: false` runs every row from reset to the end, as hfim 1.20.0. The rows are the same either way, so the key changes no Record and no measured value (`RTL_MEASUREMENT_VERSION` stays 2). A golden without checkpoints (an older package, or one measured by hfim 1.20.0), or a checkpoint file that is not the one its `trace.json` names or was taken on another testbench build, is not used: the rows run from reset and the log says why.

On `sum` (hfim-sim-rtl 0.4.0, seed 42, default draw, native form, one worker, local, the machine loaded) 1000 rows give the same 1000 records with and without checkpoints; 414 stop early. The campaign takes 9.4 and 11.5 s with checkpoints against 10.7 and 11.8 s without, and the testbench's own time (`execution_time`, summed) is 1.3 to 1.4 s against 1.5 to 1.9 s; in the docker form 11.6 s against 11.4 s. `sum` ends after 851 cycles, so a short program gains little: the gain grows with the program's length and the design's size. Many masked faults do not stop early: a flipped register-file word that the program never writes again stays different to the end.

## openC906

From hfim 1.21.0 with hfim-sim-rtl 0.4.0, `arch: riscv64` runs openC906 at commit b0c06eb in its default configuration (RV64GC with the FPU, 32 KiB I-cache and D-cache, Sv39 MMU, PMP), testbench `hfim-rtl-c906`, board `hfim-rtl-c906`. The template [hfim-template-c906-baremetal-rtl](https://github.com/HI-REST/hfim-template-c906-baremetal-rtl) has the board, the startup and `mmult`:

```sh
cd hfim-template-c906-baremetal-rtl
hfim run campaigns/mmult/register.yaml    # 200 flips over every flip-flop
hfim run campaigns/mmult/gpr.yaml         # 200 flips in x1..x31
```

- The board has the memory map of QEMU virt (64 MiB of RAM at `0x80000000`, the exit device at `0x100000`, a UART at `0x10000000`), so the ELF of the nezha-c906-qemu template runs unchanged and a fault list can be replayed on QEMU's `c906fdv`. From template 0.5.0 (hfim-sim-rtl 0.8.0) the startup sets the caches as a real C906 boot does (Sophgo's FSBL, T-Head's smart_run): MCOR `0x30013` invalidates the caches, BHT and BTB, MHCR `0x7F` turns on the I-cache, the D-cache (write-back with write-allocate), the return stack, the branch predictor and the BTB, and MHINT `0x610C` turns on the D-cache prefetch, the I-cache prefetch of the next line and AMR (stores that stream over consecutive lines go to the bus without allocating). Template 0.4.x kept the D-cache off (MHCR `0x71`). The testbench checks an I-cache line against its last fill, a refill (AXI ID 0) or a prefetch (ID 1). hfim-sim-rtl 0.8.0 maps the exit device and the UART strongly ordered and not cacheable (a patch of the C906's system map), which changes openC906's cycles with the D-cache off too (`sum`: 1,699 instead of 1,702).
- The targets are the 4,317 flip-flops of the core (30,128 bits), named by their instance path below the wrapper, and from hfim-sim-rtl 0.7.0 its 544 memories (585,566 bits: the I-cache and D-cache data and tags, the BHT, the JTLB and a few register arrays), one target each with its width, depth and family. `target_elements: [all]` is the flip-flops alone, as before 0.7.0; a name or a path glob reaches a memory (the tags, BHT, JTLB have no family of their own), and the caches' data arrays are `fault: cache_l1i` and `cache_l1d` ([Caches](#caches)). `fault: register` takes the integer registers by their ISA name, `x1` to `x31`: the package tags each one's flip-flops (`"arch_reg"` in `targets.json`). 317 targets (2,127 bits: the debug module, the vector unit's fields, the PLIC's bus) are dead by parameter, from Yosys, and pruned by default. Before hfim-sim-rtl 0.7.0 the cache, BHT and JTLB arrays were no targets (only a build with `HFIM_RTL_C906_MEMORIES=1` added them, one target per word, 71 MB of list).
- **The D-cache, as the golden measures it.** The template's startup turns the D-cache on (MHCR `0x7F` and MHINT `0x610C`, template 0.5.0; 0.4.x wrote `0x71`, the D-cache off). With hfim-sim-rtl 0.8.0 (`archs.riscv64.mhcr_trace` and `dcache`) HFIM does not assume it: every golden records the MHCR the program runs with (`rtl.mhcr` in `trace.json`: at reset, at `fim_init`, at the end, every change, and whether DE is on over the whole injection window), `rtl_targets.json` and `results.txt` state it, and the testbench reads the observables at the end as a load of the core would, through the D-cache, so a program that keeps its result in a dirty line (MHCR `0x7F`, as the boot firmware of real C906 parts writes it) is judged by it. The D-cache's write policy is fixed in this RTL: MHCR.WB is the constant 1 (no write-through), and MHCR reads back with WB and WBR set (`0x71` reads `0x179`, `0x7F` reads `0x17f`). With hfim-sim-rtl 0.7.0 the observables are read from the RAM: HFIM refuses a golden whose D-cache line trace shows a fill, even one of a program that cleans the D-cache before `fim_exit`, since the trace cannot tell the two apart (0.8.0 reads through the D-cache); with an older package, which traces neither, it logs that it cannot tell. hfim-sim-rtl 0.8.0 lays the writes still pending at the end over the observables (`observed_pending`). A golden with a pending store the testbench could not apply (`unready`, `unordered`) is refused, since its result is incomplete. A fault row with one keeps its class, and its evidence (`observed_incomplete`) and `results.txt` list it. The D-cache's flip-flops (its control and its refill and write-back state) stay targets and are drawn like any other.
- **The UART is the output.** What the program writes to the UART (`0x10000000`) is the run's output, as QEMU's console is: it is in each row's evidence (`uart`) and decides `detected` with a `detection_string`; `sdc` is decided by the observables, as on QEMU with `observable_outputs`.
- A run ends as `crash` at the first exception the core takes; the message names the cause (`trap: load access fault (mcause 5), first bus error at 0x1f4`; 0x1f0 before hfim-sim-rtl 0.8.0, which filled the line). An address outside the map is answered with a bus error, which the core turns into an access fault. This is a policy, not what the program would do next: the template's program has no trap handler (`mtvec` is 0). On QEMU (the nezha-c906-qemu template, the same program) an unhandled trap jumps to `mtvec` and loops until the campaign's timeout, so the same fault is `crash` here and `timeout` there; a comparison of the two backends counts them as one class only where QEMU is seen to take the exception.
- Pruned as never read: with hfim-sim-rtl 0.5.0, the integer and floating-point registers the golden never reads (on `mmult` 13 registers, 832 bits; on `gpr.yaml` 12 of x1..x31, 768 bits). With 0.4.x the read trace judges no element of this design and nothing is pruned as never read.
- `timeout: auto` is 1.5x the golden's wall time with a 30 s floor; a hang runs to the cycle budget (10x the golden's cycles), which on `mmult` takes about 45 s (native, local, four workers, mean of the 45 hangs of `gpr.yaml`, hfim-sim-rtl 0.8.0 with the D-cache on; 55 s with it off on 0.7.0), so the template states `timeout: 600`.

On `mmult` (108,325 cycles, 59,199 instructions), 200 flips over every flip-flop (seed 42) give 198 masked and 2 timeouts: most of the core's flip-flops are in units `mmult` does not use (the vector unit, the debug trigger unit, the MMU with translation off). 200 flips in x1..x31 (`gpr.yaml`, seed 7) give 160 masked, 14 SDC, 3 crashes and 23 timeouts. With hfim-sim-rtl 0.5.0, which prunes the registers the golden never reads, the same campaigns draw other faults: 195 masked, 1 SDC and 4 timeouts over every flip-flop (2.3% failures over all 30,128 bits, 0.97% to 5.2%), and 127 masked, 26 SDC, 6 crashes and 41 timeouts in x1..x31.

With the D-cache on (template 0.5.0, hfim-sim-rtl 0.8.0, native, seed 42 and 7 as above) `mmult` takes 80,749 cycles (59,205 instructions, `fim_init` at cycle 10,454): its window is 70,295 cycles instead of 98,960, since a load that hits the D-cache does not wait for the bus. Over every flip-flop it gives 191 masked, 5 SDC, 2 crashes and 2 timeouts (4.5% failures, 2.4% to 8.3%, Wilson 95%); with the D-cache off on the same package (MHCR `0x71`) 195 masked, 1 SDC and 4 timeouts (2.5%, 1.1% to 5.7%), the reference rows of hfim-sim-rtl 0.6.0 column for column. The intervals overlap: 200 rows do not tell the two rates apart. With the same seed, 28 of the 200 rows flip the same bit of the same target, none at the same cycle (the windows differ), and none of the 28 changes outcome; the populations differ too (27,105 bits drawn from instead of 27,169: the golden reads other registers). With the D-cache off three of the four hangs are in the MMU, the instruction buffer and the LSU's line fill buffer, the fourth in a BIU write entry (`wtable_vld`); with it on, one hang is in that BIU write entry and one in the RTU's write-back (`wb_wb_rbus_preg`), and of the 25 rows whose target is below `x_aq_lsu_top` one is an SDC (the store buffer's merge data); with it off 34 such rows, one the line fill buffer's hang. In x1..x31 (`gpr.yaml`) it gives 117 masked, 28 SDC, 10 crashes and 45 timeouts (41.5% failures, 34.9% to 48.4%, against 36.5%, 30.1% to 43.4%, with the D-cache off): the intervals overlap, so 200 rows do not tell these rates apart either. 13 registers are never read (832 bits pruned, 768 with it off).

On openC906 most masked faults never return to the golden's state: of 146 masked rows of the 200 that did not stop early, 133 differed at every later checkpoint in the flipped flip-flop alone (a vector-unit or debug-trigger register, a CSR, an FP or integer register the program never writes again). hfim-sim-rtl 0.4.0 also stops a bit flip whose state differs only in integer or floating-point registers the golden never reads again (their index on no read port of the register file until its end; such a register reaches nothing else, [PROTOCOL.md](https://github.com/HI-REST/hfim-sim-rtl/blob/main/PROTOCOL.md#openc906)); any other difference runs to the end. On `mmult`, 1000 flips over every flip-flop (hfim-sim-rtl 0.4.0, seed 42, four workers, native form, local) give the same 1000 rows with and without checkpoints (every column but the timestamp and the wall time), 286 stop early (43 by unread registers); the testbench's time is 3,427 s against 14,988 s (4.4x) and the campaign 1,380 s against 4,597 s (3.3x). On `gpr.yaml` (200 flips in x1..x31) 149 rows stop early (112 by unread registers), the same 200 rows, 1,512 s of testbench time against 2,679 s and 814 s against 1,000 s of campaign: its 23 timeouts run to the cycle budget either way and take 90% of the time.

## Several cores (rocket4)

From hfim 1.26.0 with hfim-sim-rtl 0.9.0, the board `hfim-rtl-rocket4` runs the design `rocket4`: four Rocket cores (Rocket Chip 052ab7b, RV64GC), each with a 32 KiB I-cache and D-cache, the D-caches coherent through a TileLink broadcast hub, no L2, 256 MiB of DRAM at `0x80000000`; testbench `hfim-rtl-rocket4`. The cores share one clock, so a cycle names one instant of the whole machine, and a run is deterministic: the same seed gives the same rows, the same faultlist the same results.

Two designs are riscv64, so the package's manifest picks rocket4 by the board (`machines.hfim-rtl-rocket4`, PROTOCOL.md "Design selection by machine"): a campaign whose `board.yaml` names `hfim-rtl-rocket4` runs it, and its `arch`, when stated, must be `riscv64`. A campaign that runs openC906 today (board `hfim-rtl-c906`, or none, `arch: riscv64`) runs it unchanged. hfim-sim-rtl 0.9.0 requires hfim 1.26.0 or later: an older core refuses the whole package and keeps 0.8.0, whose PicoRV32 and openC906 records are 0.9.0's.

```yaml
# board.yaml
board: {name: hfim-rtl-rocket4, architecture: riscv64}
cpu: {cores: 4}
```

```yaml
num_cores: 4                 # must be the design's 4
target_core: random          # a core (2), a list ([0, 2]) or random
fault: register
target_registers: [x1, x2, x8, x9, x10, x11, x12, x13, x14, x15]
fault_model: single_bit_flip
injection_mode: breakpoint   # or icount, the default
inject_at_symbol: test_thread
hang_icount_factor: 2        # a hang runs to 2x the golden's cycles
timeout: 900                 # wall seconds a row may take
```

**Cores.** Core `k` is the core whose hart id is `k` (0 to 3), `target_core` `k`. `num_cores` must be 4: `num_cores: 2; the rocket4 design of hfim-sim-rtl@0.9.0 has 4 cores, so a campaign on it states num_cores: 4 (target_core chooses the core each fault lands on).` A single-core design refuses `num_cores` above 1 with `has one core`. When the ELF has `fim_cpu_hart` (the program's CPU-to-hart map, [Multicore](../manual/multicore.md#memory-per-core)) the golden reads it into `trace.json` `cpu_harts` and warns when CPU `i` is not core `i`.

**What it takes.** `fault: register` on x1 to x31 of a core, `single_bit_flip`. Refused at setup with their reason: `flop`, `memory`, `cache_l1i`, `cache_l1d` (`fault: flop: the rocket4 design of hfim-sim-rtl@0.9.0 takes register faults only (the integer registers x1..x31 of each core); its flip-flops, the memory, the caches and the float registers are not targets in this version.`), `stuck_at_0` and `stuck_at_1`, and at load `f0` to `f31` and `pc`. Rocket's register file is a memory of 31 words (`rf_31x64`) whose ports take the index inverted: `xN` is `Memory[31 - N]`, which the package proves; the row names `xN` and the evidence the target and its core.

**How a run ends.** Zephyr's `fim_exit` writes no device (it is a `wfi` loop), so the retirement of `fim_exit` by any core ends the run (`--exit-addr`), with `fim_exit`'s argument as the exit code. A trap is normal under Zephyr (an `ecall`, a timer interrupt): a run is a `crash` when a core retires the program's fatal handler (`z_fatal_error`, `--crash-addr`, when the ELF has it), or traps before its `mtvec` holds a handler. A run that reaches the cycle budget is a `timeout`, whatever the cores are doing (one spinning in `wfi` is not an end). The definitions are the testbench's, not QEMU's: there a crash is Zephyr's `ZEPHYR FATAL ERROR` on the console or a stop other than `fim_exit`, and a timeout is a wall-clock limit.

**The result.** The observables are what a load would read at the end: a byte from the core whose D-cache holds its line Dirty, else from the DRAM, with each core's committed stores still on their way laid on top; no cache flush is needed before `fim_exit`. Every golden proves the reading (`dcache_check`: every valid line against the DRAM or the stores of all cores, every stored byte against the last store to it) and is refused when the check fails; `trace.json` `rtl.dcache_check` keeps it. A row whose observed line was on its way to the DRAM at the end (`observed_pending.releases`) keeps its class and says so in `results.txt`, as openC906's pending stores do.

### When the fault lands on several cores

Two ways to choose the instant, both a clock cycle of the whole machine:

| `injection_mode` | Instant | Core |
|---|---|---|
| `icount` (default) | a cycle uniform from the first retirement of `fim_init` by any core to the cycle before the end | drawn after the register, the bit and the cycle, uniform over `target_core`'s cores |
| `breakpoint` with `inject_at_symbol` | an arrival of a core at the symbol in the golden, uniform over the arrivals in the window | drawn last, uniform over `target_core`'s cores, independent of the arriving core |

In `icount` mode the RTL backend draws its own faults as for one core (a bit uniform over the registers' bits, a cycle uniform over the window) and the core last, so a single-core campaign keeps its stream bit for bit; `faultlist.csv` has a `target_core` column.

In `breakpoint` mode the golden records every retirement of the symbol's first instruction (`inject_at_symbol` plus `inject_at_offset`) by any core: `trace.json` `rtl.arrivals` holds those from `fim_init` to the end, `[cycle, core]` in cycle order and core order within a cycle, and `window_hits` their count at the symbol. The faults are drawn as QEMU and the hardware backend draw a breakpoint campaign (`FaultlistBuilder`): the point (no draw), the register, the bit, the hit `hit_instance` K uniform over the arrivals, the core last. So a seed gives the same rows on QEMU and on rocket4 when both goldens count the same arrivals (`zephyr_pi`: 16, one per thread). Row K's fault is written at the cycle of the K-th arrival; `instruction_count` holds the symbol's address, as on QEMU, and `cycle` the cycle. The fault's core and the arriving core are drawn apart and differ in most rows (with four cores and `target_core: random`, three rows in four): `arrival_core` is the core whose arrival it is, `harts_at_pc` every core that arrived on that cycle. `target_core: arriving` puts each fault on its arrival's core instead (no core is drawn; `target_core` equals `arrival_core`).

**How the register is written, against a GDB stop.** On QEMU and on the board GDB stops every hart at the breakpoint: each hart is between two instructions, the arriving one has executed nothing of the symbol (its pc is the symbol), and the flip is written into a register no instruction is reading; the next instruction to read it sees the flip. On rocket4 nothing stops. The testbench XORs the bit into the register file of the fault's core right after the clock edge on which the arriving core retires the symbol's first instruction, and the machine runs on with the instructions in flight on every core: Rocket's five-stage pipeline holds up to four younger instructions of each core already fetched. So the symbol's first instruction has already executed (in `test_thread`, the `addi sp, sp, -N` that opens its frame has written `sp`); an instruction that read the register before the edge, through the register file or the bypass, computes with the old value; one that writes the register at a later edge overwrites the flip; and the other cores are mid-instruction wherever they are. A row compared with QEMU's same row differs by this, besides the cores' own timing.

A replayed `faultlist_csv` names the point by its address (`instruction_count`) or by `inject_symbol` (and `inject_offset`) with `instruction_count` blank, resolved in the campaign's ELF: one list then runs on two ELFs that link the program at other addresses (the QEMU and RTL templates of `zephyr_pi`, `0x800002b4` and `0x812002b4`). Every row is checked before the first runs: its point is the campaign's, its `hit_instance` below the golden's arrivals (`hit_instance 16 is not an arrival of the golden at 0x812002b4 (test_thread): it has 16 in the injection window (0 to 15); a row is never redrawn`), its `target_core` a core of the design and one the campaign's `target_core` allows. A row is never redrawn. A golden of another point, or of an `icount` campaign, has no arrivals there; the point is in the golden's key, so a breakpoint campaign measures its own. The golden of a design of several cores records its cores, arrivals and observed proof from hfim 1.26.0 (`RTL_MEASUREMENT_VERSION` 8); a single-core golden records what it did before, and is measured again once because the version is in its key. PicoRV32 and openC906 refuse `breakpoint`.

**Results.** `injections.csv` has `target_core` and `target_cluster` on every row, and in `breakpoint` mode `hit_instance`, `arrival_core`, `harts_at_pc` and `inject_symbol`; `report.tsv` appends `arrival_core` and `harts_at_pc` after the hart columns. `results.txt` has a per-core table (PER-HART BREAKDOWN), named by `board.yaml`'s `cpu.harts`. `target_pc` (where the fault's core was) stays blank: the testbench does not report it. Each row's evidence names its core and, in `breakpoint` mode, the arrival (`requested.arrival`: hit, cycle, core, the cores on that cycle).

**Cost.** A run of `zephyr_pi` is about 6.1 million cycles at about 48,000 cycles a second (hfim-sim-rtl 0.9.0's measure before the release, native, one process; 47,900 each with ten at once): about two minutes a row, so 200 rows on ten workers take about 0.7 h. Rows start from the golden's checkpoints and a bit flip whose whole state is the golden's again stops early (the package compares a cheap state first and the whole state, byte for byte, at most three times a row). State `hang_icount_factor` (a hang runs to that multiple of the golden's cycles; the default 10 is about 20 minutes a hang) and a `timeout` above the longest row.

## Caches

From hfim 1.24.0 with hfim-sim-rtl 0.7.0 (its manifest's `archs.riscv64.cache_trace: true`), `fault: cache_l1i` and `fault: cache_l1d` flip a bit of a word of openC906's L1 instruction or data cache: the memories the package tags with that family (the I-cache's 16 RAMs of 2048 x 8 bits, the D-cache's 256 of 1024 x 1 bit, 262,144 bits each). The row names the word, `<memory>[<index>]`, and its bit; the testbench writes it after the rising edge of the cycle and reads it back, as a flip-flop. `cache_lines` is gem5's key:

- `valid` (the default): the fault hits a line that holds data at its cycle. Every golden of such a package records each line's fills and invalidations from the caches' valid bits and tags (`rtl.cache_trace` in `trace.json`) and where a line's 64 bytes are in the data array, checked at the end by the testbench (`RTL_MEASUREMENT_VERSION` 5: a golden of hfim 1.23 has no line trace and is measured again; 6, hfim 1.25.0: the D-cache's layout and the MHCR, so a golden of 1.24 is measured again). A failed check (a valid line that does not hold what it should, or with the D-cache a stored byte that does not read back) refuses `valid`; `rtl_targets.json` records it (`lines.check`). The draw takes a cycle uniform over the cycles of the window at which some line is valid, a line uniform among those valid after its rising edge, and a bit uniform over the line's 512; a stuck-at holds from the window's first cycle. `rtl_targets.json` names each row's line, set, way, byte and address (and for the D-cache the bit of the byte and whether the line is dirty then). As on gem5, the rates are over this conditioned population, not the array.
- `all`: a bit uniform over every bit of the data array and a cycle uniform over the window, valid line or not.

`faultlist.csv` replays as any RTL list: each row is a word of the family's memories, a bit inside it and a cycle of the golden. The evidence of each row (`rtl_evidence/`) has the testbench's own view of the line when it wrote the fault (`cache_line`: set, way, valid, tag; for the D-cache also the bit and the dirty bit). Refused at load or setup: a cache campaign on PicoRV32 (no cache) or on a package before 0.7.0, `cache_l1d` drawn with `valid`, or with `cache_lines: valid` stated, on a package before 0.8.0 (no D-cache layout; a replay of `faultlist.csv` runs), `cache_set`, `cache_way` and `cache_level_sweep` (gem5 only), `bit_width`, `multi_bit_count` and `include_pruned_targets`. `cache_tag`, `branch_pred` and `tlb` stay refused with a pointer to `flop` and a path glob.

The I-cache holds what the program fetched, so most of it is never valid: in `mmult` six lines (384 bytes) are filled, the last two just after `fim_init` (cycles 9,367 and 9,391), and none is invalidated. A fault there acts when the core fetches the faulty word again; a fault in a line that is not valid is overwritten by its next fill or never read. Measured on `sum` for RV64: the low byte of the loop's `c.addw a5,a5,a3` (byte 24 of the line at `0x80000040`, the word 11 of `x_aq_spsram_2048x32_0.x_aq_f_spsram_2048x32.ram0.mem`), bit 2 flipped at cycle 1300 with the line valid, is an sdc (`result` `0x80000255`), where the same flip in the RAM is masked because the loop runs from the cache; at cycle 1100, before the fill, it is masked with the golden's state.

**The D-cache, as the golden measured it.** With hfim-sim-rtl 0.8.0 the golden's MHCR (`rtl.mhcr`) decides what a `cache_l1d` campaign says: when DE is 0 at every cycle of the injection window the setup warns `the program keeps the D-cache off (MHCR 0x179, ...)` with the value it measured, `rtl_targets.json` and `results.txt` repeat it, and `cache_lines: valid` is refused (`no line of the l1d cache is valid at any cycle of the injection window`); when DE is 1 over the whole window there is no warning; when DE changes within the window the warning says so and gives the measured MHCR, without claiming what a fault at DE 0 does (the lines stay valid). The package gives the D-cache's layout (each line 512 words of one bit, in 256 RAMs of 1024 x 1 bit) and its dirty bits, so `valid` draws from clean and dirty lines alike. With hfim-sim-rtl 0.7.0 (no MHCR trace) the warning says only what the line trace shows (`the golden fills no line of the D-cache`), and a draw with `valid` is refused at setup (a replay runs).

Measured on `mmult` with hfim-sim-rtl 0.8.0 (native, 8 workers, seed 42, 200 rows). With template 0.4.x's start.S (MHCR `0x71`, read back `0x179`): golden 108,322 cycles, the warning, `valid` refused, `all` 200 masked (a row: mean 3.2 s, median 3.3 s). With start.S at MHCR `0x7F` (read back `0x17f`, the D-cache on from cycle 1,084): golden 79,987 cycles, the result read through the D-cache equal to the `0x71` golden's, 49 D-cache lines valid, all dirty at the end, the layout check 49 of 49 and 3,084 of 3,084 stored bytes; `cache_lines: valid` gives 68 masked and 132 SDC (66%, 59% to 72%), every row on a line valid at its cycle by the golden's events and by the testbench's own `cache_line`, campaign 70 s (a row: mean 2.4 s, median 2.4 s); its `faultlist.csv` replayed gives the same 200 rows.

The template from 0.5.0 (MCOR `0x30013`, MHCR `0x7F`, MHINT `0x610C`; `cache_l1d.yaml` with `cache_lines: valid`, native, four workers, seed 42, 200 rows): golden 80,749 cycles and 7.3 s (one run), the D-cache on from cycle 2,126, 38 lines valid, all dirty at the end and none written back, the layout check 38 of 38 and 3,084 of 3,084 stored bytes. A and B are in the cache before `fim_init` (33 lines); with AMR most stores to `result` stream to the bus without allocating, so 4 of its 16 lines are allocated (cycles 14,150 to 27,357), and one stack line. It gives 55 masked and 145 SDC (72.5%, 65.9% to 78.2%): counted by the byte each row flips, 78 of the 81 rows in B are SDC (every row of the product reads it), 44 of 84 in A (a row of A is read once), 23 of 26 in `result` (a flip before the word's store is overwritten), and the 9 on the stack are masked. Every row is on a line valid and dirty at its cycle by the golden's events and by the testbench's `cache_line`; campaign 253 s (load 50 to 52 on 64 cores; a row: mean 4.91 s, median 4.78 s); its `faultlist.csv` replayed gives the same 200 rows, every column but the times. `cache_l1i.yaml` there fills eight lines (the I-cache prefetch adds the line after a miss), the check 8 of 8, and gives 165 masked, 11 SDC, 13 crashes and 11 timeouts (159, 17, 16 and 8 with the D-cache off).

## Memory

From hfim 1.23.0 with hfim-sim-rtl 0.6.0 (its manifest says `memory_faults: true`), `fault: memory` corrupts the testbench's RAM, the memory chip outside the design, with the keys and rules of `fault: memory` on QEMU ([Memory](../manual/fault-targets/memory.md#on-rtl)): the window from the ELF, an access of `memory_access_size` bytes aligned to it, its bits, and a clock cycle of the golden's window. The testbench writes the access after the rising edge of the cycle and after that edge's RAM writes, and reads it back; HFIM checks the readback against its fault arithmetic, as for a state element. A stuck-at is forced again after every later bus write to a byte of the access. With such a package every golden also records the lowest `sp` from `fim_init` (`stack_sp_min`, the bottom of `.stack-live`) and the RAM words it reads (`rtl.ram_trace`, used by `prune_unread_memory`, off by default). The checkpoints hold the RAM, so a memory bit flip the program overwrites stops early.

Measured (hfim-sim-rtl 0.6.0, native form, seed 42, `memory_access_size: 4` but 8 on the C906 stack):

| Campaign | Window | Rows | Early stops |
|---|---|---|---|
| `sum`, `memory_bss.yaml` | `.bss`: `result`, 4 bytes | 187 masked, 13 SDC | 61, the 200 rows equal to `rtl_checkpoints: false` |
| `sum`, `.rodata` | the 32 integers, 128 bytes | 103 masked, 97 SDC | none (a flipped integer stays in RAM); rows equal |
| `sum`, `memory_stack.yaml` | `.stack-live`, 32 bytes | 200 masked | |
| `mmult`, `memory_bss.yaml` | `.bss`: A, B, result, 3,072 bytes | 59 masked, 141 SDC | 17, the 200 rows equal to `rtl_checkpoints: false` (267 s against 415 s on four workers) |
| `mmult`, `memory_stack.yaml` | `.stack-live`, 32 bytes | 200 masked | |

With the D-cache on (template 0.5.0, hfim-sim-rtl 0.8.0) `memory_bss.yaml` gives 186 masked and 14 SDC, and `memory_stack.yaml` 200 masked. A and B are in the D-cache before `fim_init` and stay there dirty, and every load reads the cache, so no load reads their flips in the RAM (134 rows, all masked). Most stores to `result` go to the RAM without allocating (AMR), and the result is read from the RAM where no line holds it: the 14 SDC are all in `result`. The RAM is read again only when a line is filled again, as code is for the I-cache. QEMU models no cache: in a `faultlist_qemu.csv` replay there a load reads the flip.

The 200 rows of `mmult` `memory_bss.yaml`, replayed on QEMU `c906fdv` from its `faultlist_qemu.csv` (each at the golden's `fim_init_icount` + `instret`, same ELF, same window and access size), read the same value before the flip on 199 rows, and all 199 end in the same class (58 masked, 141 SDC). The other row flips a word of `result` while the store that writes it is in flight: the core has retired the store, so QEMU has written the word (0x22f) and the flip stays (`sdc`), but the bus write lands on the RTL RAM after the cycle of the fault, reads 0x0 before it and overwrites the flip (`masked`). On PicoRV32 there is no QEMU model to compare with.

## Fault models

| Model | Keys | What happens |
|---|---|---|
| bit flip | `fault_model: single_bit_flip` | the bit is XORed once, after the rising edge of the cycle |
| stuck-at | `fault_model: stuck_at_0` or `stuck_at_1` with `fault_persistence: permanent` | the bit is forced after every rising edge from the start of the window (the first fetch of `fim_init`) to the end of the run; in memory, after every bus write to a byte of the access |

A transient stuck-at and a permanent bit flip are refused, and so is `multi_bit_count` above 1 except on `memory`. A stuck-at is a defect there from the start: from hfim 1.22.0 its seeded draw picks only the bit, and every fault starts at the window's first cycle (`RTL_MEASUREMENT_VERSION` 3; hfim 1.21 drew its cycle as a flip's). A `faultlist_csv` row keeps its own cycle. A bit flip's draw is unchanged.

## When the fault lands

The instant is a clock cycle counted from the release of reset. HFIM's instruction-count fields carry it: in a fault list `instruction_count` is the cycle, and in `injections.csv` both `instruction_count` (kept, so a replay, `faultlist_csv` of an `injections.csv` and older readers find it where they did) and `cycle` hold it. On openC906 the testbench also counts the instructions the core retires, and `instret` is where the fault is in the program: the instructions retired from the first one of `fim_init` to the fault. PicoRV32 leaves it empty. hfim-sim-rtl 0.4.x counts one instruction short when one retires on the fault's own edge (87 of the 200 rows of `gpr.yaml`); 0.5.0 counts it (200 of 200 against the retire trace). The golden's `total_instructions` is the cycle of its exit write and `fim_init_icount` the cycle of the first fetch of `fim_init`. On PicoRV32 an instruction takes about four cycles, so a fault at a cycle can land in the middle of an instruction: a register flipped while an instruction already holds its old value in an operand register is overwritten when that instruction writes back.

`injection_mode` is `icount` or unstated. `breakpoint` with `inject_at_symbol` is the arrival of a core at that symbol, on rocket4 ([Several cores](#several-cores-rocket4)); PicoRV32 and openC906 record no arrivals and refuse it (`injection_mode: breakpoint: the picorv32 design of hfim-sim-rtl@0.9.0 records no arrivals at a symbol ... Use injection_mode: icount`). `stepi` and `timer` are refused.

## Parameters

| Key | Values | Default |
|---|---|---|
| `simulator` | `hfim-sim-rtl@0.7.0`, or the short `rtl@0.7.0` | required |
| `arch` | `riscv32` (PicoRV32), `riscv64` (openC906, hfim-sim-rtl 0.4.0; rocket4, chosen by its board, 0.9.0) | `riscv32` |
| `num_cores` | the design's cores: 1, or 4 on rocket4 | `1` |
| `target_core` | rocket4: a core (`2`), a list (`[0, 2]`), `random`, or with `breakpoint` `arriving`, the core of each fault's arrival ([Multicore](../manual/multicore.md#choosing-the-hart)) | `random` |
| `injection_mode` | `icount` (a clock cycle), `breakpoint` with `inject_at_symbol` and `inject_at_offset` (rocket4: an arrival at the symbol) | `icount` |
| `simulator_backend` | `rtl` | `qemu` |
| `fault` (or `target_types`) | `flop`, `register`, `memory`, and on openC906 `cache_l1i`, `cache_l1d` | required |
| `target_elements` | `flop`: `all`, register files, state elements, path globs, and openC906's memories by name or glob | required |
| `cache_lines` | `cache_l1i`, `cache_l1d`: `valid` (the lines valid at the fault's cycle), `all`; `cache_l1d` `valid` needs hfim-sim-rtl 0.8.0 | `valid` |
| `target_registers` | `register`: `x1` to `x31` or ABI names | required; `auto_registers` is QEMU and gem5 only |
| `section`, `target_symbol`, `memory_start`, `memory_end`, `memory_access_size`, `bit_width`, `multi_bit_count` | `memory`: as on QEMU | |
| `prune_unread_memory` | `memory`: `true` leaves out the accesses the golden never reads | `false` |
| `fault_model` | `single_bit_flip`, `stuck_at_0`, `stuck_at_1` | required |
| `fault_persistence` | `transient` (bit flip), `permanent` (stuck-at) | `transient` |
| `hang_icount_factor` | number above 1.0, a multiple of the golden's cycles | `10` |
| `faultlist_csv` | a fault list to replay row by row | |
| `num_workers` | 1 or more | 1 |
| `max_instructions` | the golden's cycle limit | 50000000 |
| `include_pruned_targets` | `true`, `false`, or a list of `dead_by_parameter`, `never_read` | `false` |
| `rtl_checkpoints` | `true`, `false`: start each row from the golden's checkpoints and stop a bit flip early | `true` |
| `sampling` | refused: the adaptive stop is not on RTL yet | |

`num_workers` above 1 runs that many testbenches at a time, a few rows ahead of the one the campaign records; there are never more testbench processes (or containers) than workers, nor more than `HFIM_RTL_MAX_TESTBENCHES` when the machine sets it. Each run starts from reset or from the golden's checkpoints, so the rows are the same as on one worker, and an interrupted campaign keeps every row it recorded and leaves no testbench behind. A row whose testbench passes the campaign's `timeout` (wall clock) or dies is an `infrastructure_failure`; its testbench is removed and a new one runs the rows after it. A row can therefore run before its `injection_start` hook: a hook that must run before its injection needs `num_workers: 1`. All keys: [Configuration keys](../reference/configuration-keys.md).

## Results

An RTL campaign writes the same files as a QEMU campaign, plus its own evidence:

```text
results/<campaign_id>/
├── injections.csv          one row per injection
├── faultlist.json          what each injection was asked to do
├── faultlist.csv           the seeded draw, replayable with faultlist_csv
├── faultlist_qemu.csv      the rows on x1..x31 and in memory (openC906), for a backend that counts instructions
├── rtl_targets.json        the target list, its SHA-256, the chosen targets and their bits, what was pruned and why, the bits drawn from, and the window
├── metadata.json
├── provenance.json
├── report.tsv
├── results.txt             outcome distribution and each outcome's interval
└── rtl_evidence/
    └── injection_0001.json what was requested and the testbench's JSON line
```

In `injections.csv`, `original_value` and `faulty_value` are the target's value read before and after the write; `cycle` and `instret` say when ([When the fault lands](#when-the-fault-lands)). With hfim-sim-rtl 0.5.0 a `masked` row also has `masked_state`: `state_equal` when the model's whole state at the end of the run is the golden's (always on an early stop at a checkpoint), `latent` when some state still differs (a register the program never reads again, a vector-unit field). It is a sub-label: the row is `masked` either way and no rate changes; an older package leaves it empty. On `sum` (seed 42) 87 of the 174 masked rows are `state_equal` (the 73 that stop early among them) and 87 `latent`; on `mmult` (`register.yaml`) 57 of 195 and 138.

`results.txt` has a STATISTICAL SAMPLING block. The draw is seeded and uniform over every bit and every cycle, so a campaign of fixed `num_injections` is a simple random sample: each outcome (and `failure`, every outcome but masked) gets its Wilson interval at 95%, and an outcome with no event the rule of three (3/n). When the draw pruned targets, the block prints the bits chosen and the bits drawn from, and each rate over every chosen bit: the pruned faults are all masked, so a failure rate times bits drawn from / bits chosen is the rate of the whole chosen population, and its interval rescales the same way. On `sum` (seed 42) the default draw picks from 985 of 1,802 bits: its 11 SDC in 200, 5.5% [3.1%, 9.6%], are 3.0% [1.7%, 5.2%] over every bit, inside the 2.0% [0.8%, 5.0%] the campaign with `include_pruned_targets: true` measures; failures (every outcome but masked) 7.1% [4.9%, 10.0%] against 6.5% [3.8%, 10.8%]. A `sampling:` block (the adaptive stop) is refused on RTL; set `num_injections` instead.

`faultlist_qemu.csv` (openC906) lists each row on an integer register (a `register` row, or a `flop` row on a flip-flop tagged with one in `targets.json`) as a fault on `xN`, and each `memory` row as a fault at its address (with `bit_positions` when it has several bits), at `instret` instructions from `fim_init`, with `instruction_count` empty and the RTL cycle and flip-flop beside it. A QEMU or gem5 campaign replays it with `faultlist_csv`: such a row lands at the golden's `fim_init_icount` + `instret`, the same instruction of the same ELF. The RTL backend refuses a row by `instret`. The registers are equal at that point only when no write of the register is in flight around the cycle (a load lands some cycles after it retires), so compare the rows where `original_value` agrees. On `mmult`, 20 rows of `gpr.yaml` (seed 7, hfim-sim-rtl 0.5.0) away from any write or read of their register, replayed this way on QEMU `c906fdv` (the nezha-c906-qemu template's QEMU, same ELF), read the same value before the flip on all 20 rows, and 18 end in the same class; the other two flip bit 40 or 44 of a pointer, which the C906 ignores (it has 40 physical address bits) and QEMU does not (`masked` here, `timeout` there). With 0.4.1 the same check gives 20 of 20 values as well (on those rows the instruction it misses writes no register in question), 18 of 20 classes.

The families of hfim 1.23.0 change no fault of an existing campaign (hfim-sim-rtl 0.5.0, native form): `sum` with `fault: flop`, `target_elements: [all]` gives the rows of hfim 1.22.0 on 200 (seed 42, default draw and `include_pruned_targets: true`) and 1000 rows, and `mmult` (`register.yaml`) on 200 rows, every column equal but `target_type`, `flop` where it was `register`. `mmult` with `fault: register` on x1..x31 (`gpr.yaml`, seed 7) gives the 200 rows of hfim 1.22.0 with `target_name` `xN` in place of the flip-flop that holds it, every other column equal, and the same `faultlist_qemu.csv`.

| How the run ended | Outcome |
|---|---|
| the program wrote the exit device with `fim_exit(0)`; observables equal to the golden run | `masked` |
| the same, observables differ | `sdc` (silent data corruption) |
| the same, with `fim_exit(1)` | `detected` |
| the core trapped (illegal or misaligned instruction, `ebreak`), or accessed an address outside RAM and the exit device | `crash`; the message names the trap or the address |
| the cycle budget from `hang_icount_factor` ran out | `timeout` |
| the testbench or its container did not start, died or printed no result; the image or the native install is missing; the fault never landed or its readback is wrong | `infrastructure_failure` |

On PicoRV32, `sum` with 200 single-bit flips (seed 42) over every state element but the pruned ones gives 174 masked, 11 SDC, 11 crashes and 4 timeouts (87% masked): 108 of the masked faults are in register-file words the program does read (a fault that lands after a word's last read, or that a write replaces before the next read, is masked), the rest mostly in operand and decoder registers reloaded on every instruction. With `include_pruned_targets: true` the same campaign gives 187 masked, 4 SDC, 5 crashes and 4 timeouts (93.5%); 95 of its 200 faults are on pruned targets (22 dead by parameter, 73 never read), every one masked.

## Cost

Measured with hfim 1.24.0 and hfim-sim-rtl 0.7.0, local, `register.yaml` of each template, 200 injections, build and golden included, one run each:

| Campaign | Form, workers | Whole campaign | Per injection, wall (`Duration` / 200) | Per injection, rows (`Injection time` / 200, median) | Golden |
|---|---|---|---|---|---|
| `sum` on PicoRV32 | native, 1 | 3.0 s | 0.010 s (2 s) | 0.0017 s (0.0010 s) | 0.04 s |
| `sum` on PicoRV32 | docker, 1 | 5.8 s | 0.015 s (3 s) | 0.0044 s (0.0030 s) | 0.35 s |
| `mmult` on openC906 | native, 4 | 278 s | 1.34 s (267 s) | 3.38 s (1.98 s) | 8.9 s |
| `mmult` on openC906 | docker, 4 | 291 s | 1.39 s (278 s) | 3.53 s (2.18 s) | 10.4 s |
| `mmult` on openC906, D-cache on (hfim 1.25.0, hfim-sim-rtl 0.8.0 at b593c5d, template 0.5.0, load 17 to 19) | native, 4 | 209 s | 1.00 s (200 s) | 2.74 s (2.46 s) | 7.3 s |
| `mmult` on openC906, D-cache off (hfim 1.25.0, hfim-sim-rtl 0.8.0 at 3e6c9db, MHCR `0x71`, load 6 to 7) | native, 4 | 289 s | 1.40 s (279 s) | 3.50 s (2.06 s) | 8.9 s |

The whole campaign is the command's wall time, build and golden included. `Duration` is the campaign's own wall time from its `provenance.json`, to the second ([results.txt](../reference/output-files.md#duration)); with four workers the rows' times added are 2.5 to 2.7 times it in this table.

On a Server (`sum` on PicoRV32, hfim-sim-rtl 0.6.0, native, one job per injection, 200 injections) an injection's `execution_time` is 0.0156 s on average. The testbench's share of a `sum` row is 1.7 ms native and 4.4 ms docker (`execution_time`, mean); the rest is HFIM's own work on each row. The worker's container starts once, which is most of the docker golden's 0.35 s. On `mmult` four hangs (`timeout` rows) take 52 to 58 s each, a fifth of the campaign. With 0.2.0 an injection took about 0.37 s in the docker form, where starting and removing a container for each injection takes nearly all of it, and about 0.035 s in the native form (`sum`, 200 injections, one worker, local).

## On a Server

A Server runs an RTL campaign as it runs a QEMU one: one Injection Job per row, each `run_campaign --inject-index I`, which regenerates the campaign's fault list and runs row I from reset, or from the golden's checkpoints (the prepare step's golden left them beside its `trace.json`). Every row is the one the whole campaign records at that index. A Server Job runs one testbench whatever the campaign's `num_workers` says (also in any process with `FIM_WORKER_INDEX` set); the Server's Worker Fleet and Concurrency Cap set how many run at a time. A Server account sets `HFIM_RUNTIME=native`, so the Server needs the native form of the package: `hfim-sim-rtl` in the `simulators:` of its Server Plan, which `hfim server install` and `hfim server update` build into `/opt/hfim/sim` ([Server administration](../developers/server-administration.md#simulators)). A campaign that sets `runtime: docker` is refused before anything is sent. A release with no native form (0.1.0) runs in docker there, when the worker accounts can reach Docker.

## Limitations

- **Three designs.** PicoRV32 with its default parameters (RV32I, no compressed ISA, no multiply or divide, no interrupts), and openC906 in its default configuration, its flip-flops and, from hfim-sim-rtl 0.7.0, its memories. Flip-flops of features the parameters or the board's ties turn off stay targets, pruned from the draw by default. rocket4 (hfim-sim-rtl 0.9.0): the integer registers of its four cores only, bit flips only.
- **rocket4 is not a PolarFire.** Rocket is a relative of the U54, not the U54; there is no L2 and no E51 monitor core, and mtime counts one tick every 100 cycles. A difference from QEMU or the board is a result of the design as it is.
- **Pruning is coarse in time.** A target the golden reads only before the window, or a word last read long before the fault, is still drawn; its faults count as masked.
- **State elements, memories and the RAM.** No transient faults on combinational nets. Of openC906's memories only the L1 data arrays have families of their own (`cache_l1i`, `cache_l1d`); the tags, BHT and JTLB are reached with `flop` and a glob, and `cache_lines: valid` needs the line layout the package gives (the I-cache from hfim-sim-rtl 0.7.0, the D-cache from 0.8.0).
- **One bit per fault** of a state element; a memory fault takes several (`multi_bit_count`).
- **The observables decide.** A run is judged by the observables the testbench reads from its RAM; openC906's UART is the run's output as on QEMU, PicoRV32's testbench has none.
- **No adaptive stop.** `sampling:` is refused; a fixed-n campaign gets its intervals in `results.txt`.
- **Checkpoints are of the golden only.** A fault run starts from the golden's state and compares with it; a fault whose state never returns to the golden's (a flipped register-file word the program never writes again, a stuck-at) runs to the end.

See also: [OVP backend](ovp.md) · [QEMU backend](qemu.md) · [Use another simulator](../manual/another-simulator.md)
