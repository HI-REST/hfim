# RTL backend

On the RTL backend HFIM runs your program on the CPU design itself: the Verilog of the core, compiled to a cycle-accurate model by [Verilator](https://www.veripool.org/verilator/). A fault is one bit of one state element of the design (a flip-flop, or a word of the register file), or bits of a word of the RAM the testbench gives the core, at one clock cycle. As on every backend, each run applies one fault and HFIM compares the run with a fault-free golden run of the same program, so every fault gets its own verdict.

The simulator package `hfim-sim-rtl` has [PicoRV32](https://github.com/YosysHQ/picorv32), a small RV32I core, [openC906](https://github.com/T-Head-Semi/openc906), T-Head's RV64GC C906 ([openC906](#openc906)), and from 0.9.0 `rocket4`, four [Rocket](https://github.com/chipsalliance/rocket-chip) cores on one clock ([rocket4](#rocket4-four-cores)), which its board picks (`hfim-rtl-rocket4`). A campaign's `arch` picks the design: `riscv32` (also when the campaign states no `arch`) is PicoRV32, `riscv64` is openC906; its board must be the one the package names for that arch. The package has two forms with the same testbenches and the same target lists: a Docker image with the verilated core and HFIM's testbench, and a native install that builds Verilator and the testbench on the host, without root. A Server account runs the native form.

This page gets you to a first campaign and tells you how to read it. Every detail (how a fault is injected, every key, the caches, the memory, the measurements, the cost, the Server) is in the [RTL backend reference](rtl-reference.md). What changed in each release is in the [RTL changelog](rtl-changelog.md).

## What you need

1. Docker, or for the native form git, g++, make, autoconf, flex, bison, perl, patch and python3.
2. `riscv64-unknown-elf-gcc`, to build the benchmark; for PicoRV32 with the `rv32i/ilp32` multilib (`riscv64-unknown-elf-gcc -print-multi-lib` lists it).
3. hfim-sdk 1.6 or later, which builds `--arch riscv32` and `--arch riscv64`.
4. The simulator package. In a campaign repository `hfim setup` (or the first `hfim run`) installs the version its template pins. Elsewhere:

```sh
hfim sim install rtl            # the newest release
hfim sim install rtl@0.8.0      # one version
hfim sim list
```

How long an install takes, `--from-source`, the native build and a checkout of your own: [Installing the package](rtl-reference.md#installing-the-package).

## A campaign

The template [hfim-template-picorv32-baremetal-rtl](https://github.com/HI-REST/hfim-template-picorv32-baremetal-rtl) has the board, the startup code and three benchmarks. `hfim init` copies it into a folder of its own and installs the hfim-sim-rtl and hfim-sdk versions its `hfim.yaml` pins:

```sh
hfim init picorv32-baremetal-rtl       # copies the template, installs what it pins
cd picorv32-baremetal-rtl
hfim run campaigns/sum/flop.yaml
```

With `HFIM_RUNTIME=native` set, `hfim init` installs the native form. `hfim setup` in the folder checks each pin and installs what is missing. For a changed testbench or design, a developer installs a checkout of hfim-sim-rtl instead: `hfim sim install --path <checkout>` ([Installing the package](rtl-reference.md#installing-the-package)).

It builds the benchmark, measures the golden run and draws 200 faults from seed 42. The campaign file:

```yaml
# campaigns/sum/flop.yaml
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

The template's `hfim.yaml` (0.6.0) pins `simulator: hfim-sim-rtl@0.8.0` and `core: ">=1.25.0,<2"`. The repository's `board.yaml` must name the board the package simulates, or no board at all:

```yaml
board:
  name: hfim-rtl-picorv32
  architecture: riscv32
cpu:
  cores: 1
```

The `hfim-rtl-picorv32` board has 128 KiB of RAM at `0x0`, where PicoRV32 resets, and the exit device that `fim_exit()` writes at `0x100000`. Every loaded segment of the ELF must lie in that RAM and the entry point must be `0x0`.

### openC906

The template [hfim-template-c906-baremetal-rtl](https://github.com/HI-REST/hfim-template-c906-baremetal-rtl) has the board, the startup and `mmult`:

```sh
hfim init c906-baremetal-rtl           # copies the template, installs what it pins
cd c906-baremetal-rtl
hfim run campaigns/mmult/flop.yaml        # 200 flips over every flip-flop
hfim run campaigns/mmult/gpr.yaml         # 200 flips in x1..x31
```

Its board has the memory map of QEMU virt, its startup turns the caches on, a run ends as `crash` at the first exception, and a hang runs to the cycle budget, which `timeout: auto` covers. All of it, and what these two campaigns measure: [openC906](rtl-reference.md#openc906).

### rocket4 (four cores)

From hfim 1.26.0 with hfim-sim-rtl 0.9.0 a campaign whose `board.yaml` names `hfim-rtl-rocket4` runs four Rocket cores on one clock. It states `num_cores: 4` and `target_core` (a core, a list, `random`, or with a breakpoint `arriving`), and injects bit flips into x1 to x31 of a core, at a clock cycle (`injection_mode: icount`) or at an arrival of a core at a symbol (`injection_mode: breakpoint`, `inject_at_symbol`), drawn as QEMU draws it. Nothing stops at the arrival: the fault is written with every core's instructions in flight, where GDB stops every hart between two instructions. State `hang_icount_factor: 2` and a `timeout` of about 1,800 s: a row of `zephyr_pi` takes one to eleven minutes. Everything else: [Several cores](rtl-reference.md#several-cores-rocket4).

## Fault families and targets

A campaign's `fault` picks what a fault corrupts:

- `fault: flop` (RTL only): one bit of a state element of the design, chosen with `target_elements`: `all`, names, register files, path globs.
- `fault: register`: one bit of an integer register `x1` to `x31`, chosen with `target_registers`.
- `fault: memory`: bits of an access of the testbench's RAM, with the memory window of QEMU.
- `fault: cache_l1i`, `fault: cache_l1d` (openC906): one bit of a word of the L1 cache's data array, with `cache_lines: valid` (default) or `all`.

Every other fault target is refused at load with why and what reaches the same state. The fault model is a bit flip (`single_bit_flip`) or a permanent stuck-at (`stuck_at_0`, `stuck_at_1`), and the instant is a clock cycle (`injection_mode: icount`). The table of families, the targets each design has, the fault models and when a fault lands: [Fault families](rtl-reference.md#fault-families), [Fault targets](rtl-reference.md#fault-targets), [Fault models](rtl-reference.md#fault-models), [When the fault lands](rtl-reference.md#when-the-fault-lands). Every key: [Parameters](rtl-reference.md#parameters).

### Pruned targets

Some targets cannot change the outcome of a run: those dead with the build's parameters (`dead_by_parameter`) and those the golden run never reads (`never_read`). A seeded draw leaves them out by default, so its rates are over the bits it drew from; `include_pruned_targets` takes them back. Which targets, and how `rtl_targets.json` records them: [Pruned targets](rtl-reference.md#pruned-targets).

### Checkpoints and early stop

With `rtl_checkpoints: true` (the default) each row starts from the golden's last checkpoint before its cycle instead of from reset, and a bit flip whose whole state is the golden's again stops early. The rows are the same as a run from reset to the end; only the time changes. How it works and what it saves: [Checkpoints and early stop](rtl-reference.md#checkpoints-and-early-stop).

## Results

The campaign writes its results under `results/<campaign_id>/`: `injections.csv` (one row per injection), `results.txt`, `rtl_targets.json`, `faultlist.csv` (the seeded draw, replayable with `faultlist_csv`) and the evidence of each row in `rtl_evidence/`. Every file: [Results](rtl-reference.md#results).

Each row ends as `masked`, `sdc`, `detected`, `crash`, `timeout` or `infrastructure_failure`. An `infrastructure_failure` (the fault did not land, its readback is wrong, the testbench died) is out of the rates.

In `results.txt`, read the OUTCOME DISTRIBUTION table:

- When the draw pruned targets, the table's title names the population, for example `drawn subset: 1152 of 1984 bits`, and each Percentage is over that drawn subset.
- The All bits column beside it is the rate over every chosen bit, with its interval, and the table has a FAILURE row (every outcome but masked). Compare two campaigns that pruned differently (another program, another start.S, the D-cache on or off) by the All bits rates: the rate over the drawn subset grows when fewer targets are live.
- Each outcome has its Wilson interval at 95%.

What `crash` and `timeout` mean on each backend, and how to merge them to compare RTL with QEMU: [Crash and timeout on each backend](../manual/fault-classification.md#crash-and-timeout-on-each-backend).

Most results on this page are of 200 faults. 200 faults is a check of the setup, not a measurement to publish: at a rate near 50% the interval is about +/-7 points. `hfim sampling plan --margin` gives the number of faults for the margin you need ([Statistical sampling](../manual/statistical-sampling.md#planning-a-campaign)).

Two more things to know before you read an RTL result:

- `fault: flop` with `target_elements: [all]` covers the flip-flops only, not the memories of the design. On openC906 that is 30,128 flip-flop bits against 585,566 memory bits (the caches, the BHT, the JTLB), so `all` is about 5% of the state bits. The caches' data arrays are `fault: cache_l1i` and `cache_l1d` ([Caches](rtl-reference.md#caches)).
- `section: .stack-live` on a simple `main()` (`sum`, `mmult`) gives 200 of 200 masked. `main` keeps only a few words on the stack and calls `fim_exit()` without returning, so the registers it saved are never loaded again. This is not a bug, but it says nothing about a program that returns.

## Limits and warnings

- Three designs: PicoRV32 with its default parameters, openC906 in its default configuration, and rocket4 (its integer registers, bit flips only).
- No transient faults on combinational nets; one bit per fault of a state element (a memory fault can take several).
- `fault: flop` with `target_elements: [all]` is the flip-flops alone, about 5% of openC906's state bits.
- Pruned rates are over the drawn subset; compare campaigns by the All bits column.
- Pruning is coarse in time: a target read only before the window is still drawn.
- `sampling:` (the adaptive stop) is refused on RTL; set `num_injections` instead.
- A transient stuck-at, a permanent bit flip, and `injection_mode` `stepi` and `timer` are refused; `breakpoint` only on rocket4.
- On openC906 a run ends as `crash` at the first exception; on QEMU the same program loops until the campaign's timeout, so the same fault can be `crash` on RTL and `timeout` on QEMU.
- A row the wall-clock cap stops before its cycle budget is `infrastructure_failure` and may be a hang: raise `timeout`.
- A run is judged by the observables the testbench reads; PicoRV32's testbench has no UART output.
- Checkpoints are of the golden only: a fault whose state never returns to the golden's runs to the end.

The full list, with every refusal and caveat: [Limitations](rtl-reference.md#limitations).

See also: [RTL backend reference](rtl-reference.md) · [RTL changelog](rtl-changelog.md) · [OVP backend](ovp.md) · [QEMU backend](qemu.md) · [Use another simulator](../manual/another-simulator.md)
