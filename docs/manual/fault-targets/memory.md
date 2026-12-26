# Memory

QEMU, gem5, hardware, OVP (Open Virtual Platforms) and RTL. Fault models: single-bit flip, multi-bit, stuck-at. `fault: memory`.

A memory fault changes bits in the program's RAM: a variable, a buffer, a stack frame. In a real chip this is a particle strike or a weak cell that flips a stored bit, and the program only notices when it reads that byte again. An HFIM campaign runs the program many times, applies one fault per run at a drawn instant, and compares each run with a fault-free golden run of the same program.

The question a memory campaign answers is where the fault may land. You choose a window of addresses, and HFIM draws one address inside it for each injection. There are four ways to choose the window: one variable, one section, an address range, or the stack. A variable, a section and the stack are looked up in the program's ELF (Executable and Linkable Format) file, the linked binary, so they follow the program when you rebuild it. A range given as numbers does not.

![The fibonacci memory map: .text, then .bss holding result[64] from 0x800001e0, then the 16 KB stack up to __stack_top at 0x800043e0. Below it, one bar per window: target_symbol: result and section: .bss cover the same 512 bytes, memory_start and memory_end cover 0x80000200 to 0x80000300, section: .stack covers the whole reservation, and section: .stack-live only the part from sp_min up to __stack_top.](../../assets/figures/target-memory-light.svg#only-light)
![The fibonacci memory map: .text, then .bss holding result[64] from 0x800001e0, then the 16 KB stack up to __stack_top at 0x800043e0. Below it, one bar per window: target_symbol: result and section: .bss cover the same 512 bytes, memory_start and memory_end cover 0x80000200 to 0x80000300, section: .stack covers the whole reservation, and section: .stack-live only the part from sp_min up to __stack_top.](../../assets/figures/target-memory-dark.svg#only-dark)

The figure uses the template's Fibonacci benchmark, where `result[64]` (64 eight-byte numbers) is all of `.bss`. That is why the variable and the section give the same window there.

## How HFIM applies the fault

For each injection, the campaign seed draws three things: the instant, an address inside the window, and the bit or bits to change. At the instant, HFIM stops the program, reads the memory at that address, changes the drawn bits with the fault model, writes the value back and lets the program continue. Nothing else changes, so the fault matters only if the program reads that byte before it overwrites it.

A memory fault is an address, a width of `memory_access_size` bytes (default `1`, so one byte) and the bits it changes inside those bytes. The same rule holds on every backend:

- The drawn address is aligned to `memory_access_size`.
- The bits are drawn from 0 to `8 * memory_access_size - 1`. A [`bit_width`](../../reference/configuration-keys.md#fault-model) below that narrows the draw. A wider `bit_width`, or one that is not 8, 16, 32 or 64, stops the campaign at load: it is never clamped. To fault a wider word, raise `memory_access_size`.
- Each bit is named once. A [faultlist replay](../running-campaigns.md#replaying-exact-faults) refuses a row with a bit outside the access or a bit named twice.
- QEMU, hardware, OVP, gem5 and RTL read and write exactly those bytes. `original_value` and `faulty_value` hold that word.
- When the value written is not the fault, for example a flip that changed no bit or a change outside the access, the run is `infrastructure_failure`, never `masked`. QEMU and hardware compute the value themselves and check the write before it is made. RTL reads the access back and HFIM checks it ([On RTL](#on-rtl)). gem5 writes it in the simulator, and HFIM checks the values gem5 reports. A stuck-at fault whose bit already holds the stuck value changes nothing, and that is the fault.

The word is little-endian, as on RISC-V: bit 0 is the low bit of the byte at the drawn address. Keep `memory_access_size` the same across campaigns you compare, because it changes the draw.

On gem5 the width reaches the simulator as `--fault-size`, which hfim-sim-gem5 23.4.0 and newer take. A gem5 memory campaign on an older package stops at setup and names the version it needs. Every run is checked as well: gem5 reports the size, the address and the values it wrote, and a run whose report does not state that size (an older image), names another address or another size, or shows a write that is not the fault is `infrastructure_failure`, also when gem5 exits with its teardown signal after a finished run.

### One variable

```yaml
fault: memory
target_symbol: result
```

HFIM looks the name up in the ELF symbol table and takes its address and size, so an array is covered whole and no debug information is needed. The run log names the range:

```text
Resolved target_symbol 'result' to 0x800001e0 - 0x800003e0 (512 bytes)
```

This is the narrowest window: every fault lands in that variable. The symbol must be a data object with a fixed address. `target_variable` is the same key under another name.

| Symbol | Result |
|---|---|
| file-scope variable, global or `static` | accepted |
| `static` variable inside a function | accepted, under the name the compiler gives it |
| local variable | rejected at setup: it has no symbol, because it lives on the stack |
| function name | rejected at setup as a code symbol; to fault at a code address, use `inject_at_symbol` ([When to inject](../campaign-configuration.md#when-to-inject)) |
| symbol of size zero | rejected at setup; give `memory_start` and `memory_end` instead |

A `static` inside a function gets a compiler-made name: for a `counter` inside `compute()`, RISC-V GCC writes `counter.0` and clang writes `compute.counter`. Read the real name from the built ELF with `nm`.

### One section

```yaml
fault: memory
section: .bss
```

The section name resolves from the ELF section headers to the whole section, from its start to its start plus its size. `section: .bss` is shorthand for `memory_start: .bss` with `memory_end: .bss`; setting `section` together with a different `memory_start` or `memory_end` is rejected. A section that does not exist stops the campaign with a list of the sections that do, and a section with address 0 (relocation data such as `.rela.dyn`) is refused because the program never runs from it.

### Address range

```yaml
fault: memory
memory_start: 0x80000200
memory_end:   0x80000300
```

The window is `memory_start` up to, but not including, `memory_end`. In the Fibonacci program this covers `result[4]` to `result[35]`. Either end also takes a section name. `memory_end` must be above `memory_start`. HFIM does not check a literal range against the ELF, so a range over bytes the program never reads gives only `masked` runs. When a campaign returns 100% `masked`, check the window first.

### The stack

```yaml
fault: memory
section: .stack
```

Most bare-metal ELFs carry no `.stack` section header. HFIM uses a real `.stack` header when there is one, and otherwise the first pair of linker symbols it finds:

| Lower symbol | Upper symbol |
|---|---|
| `__stack_bottom` | `__stack_top` |
| `_stack_bottom` | `_stack_top` |
| `__stack_start` | `__stack_end` |
| `_estack_bottom` | `_estack` |

`.stack` is the whole reservation, 16 KB in the template. A small program uses a few hundred bytes at the top of it, so most faults land in memory that is never read and come back `masked`. `.stack-live` narrows the window to the part in use:

```yaml
fault: memory
section: .stack-live
```

The stack grows down from `__stack_top`, so the part in use runs from the stack pointer up to `__stack_top`. Which stack pointer depends on `injection_mode`:

| `injection_mode` | Window | Covers |
|---|---|---|
| `icount`, `timer` | `sp_min` to `__stack_top`, measured for the golden run | every frame the program pushes during the run |
| `breakpoint` | the stack pointer read at the stop, to `__stack_top` | the frames live at that instant |

In `icount` and `timer` mode `sp_min` is exact: a probe run of the program reads the stack pointer after every instruction that lowers it (see [Limits](#limits)), and the result is kept beside the golden run as its envelope. In `breakpoint` mode the address is drawn over the whole reservation first and moved into the live window at the stop, so each injection still gets its own address from the seed.

### Random DRAM word

```yaml
simulator_backend: gem5
fault: memory
memory_random_fallback: true
```

gem5 only: on another backend the campaign still needs its memory range and stops at load without it. Instead of a window, the gem5 injector picks one word of `memory_access_size` bytes anywhere in the simulated DRAM (dynamic random-access memory, the main memory) for each injection, aligned to its size, and applies the fault model to the drawn bits of that word. No `memory_start`, `memory_end`, `section` or `target_variable` is needed. The rows carry an empty `target_name`, so you cannot tell from the results which variable was hit. Such a row replays only in a campaign that sets `memory_random_fallback: true`; anywhere else the empty address stops the replay at load time.

### On RTL

On the [RTL backend](../../backends/rtl.md) the memory is the testbench's RAM (PicoRV32: 128 KiB at `0x0`; openC906: 64 MiB at `0x80000000`), not the design's: it is the memory chip, the same memory `fault: memory` corrupts on QEMU and gem5. Every rule above holds as written: the window (`target_symbol`, `section`, `.stack`, `.stack-live`, `memory_start`/`memory_end`) comes from the ELF, the address is aligned to `memory_access_size`, the bits lie inside the access and `bit_width` and `multi_bit_count` narrow or widen the draw as on QEMU. It needs hfim-sim-rtl 0.6.0 (its manifest says `memory_faults: true`); an older package is refused at setup.

- **The instant is a clock cycle.** The draw is uniform over the accesses of the window, their bits and the cycles of the golden's window (the first fetch of `fim_init` to the cycle before the exit write). At that cycle, after the rising edge and the RAM writes it makes, the testbench reads the access, applies the fault model, writes it back and reads it again; a read the bus answers at a later cycle sees the fault. A stuck-at starts at the window's first cycle and is forced again after every later bus write to a byte of the access, so no read returns another value of its bits.
- **The check is QEMU's.** A readback that is not the fault model applied to the value before, or a fault the run never reached, is `infrastructure_failure`. `original_value` and `faulty_value` are the access before and after; `target_type` is `memory` and `target_name` the address, so a row compares with a QEMU row one to one. On openC906 `instret` places the row in the program and `faultlist_qemu.csv` lists it for a QEMU replay ([RTL results](../../backends/rtl-reference.md#results)).
- **`.stack-live`.** The window runs from `sp_min`, the lowest value of `x2` at the end of any cycle from the first fetch of `fim_init` to the end of the golden (read through the register file, `stack_sp_method` `rtl-x2-every-cycle` in its `trace.json`), to `__stack_top`. No probe run is needed. QEMU's probes measure from reset, so a program that pushes deeper before `fim_init` than after it gets a wider window there.
- **`prune_unread_memory: true`** (RTL only, off by default) leaves out of the draw the accesses no byte of which the golden reads (its RAM read trace): a fault there is masked at any cycle. Off, the population is the one QEMU draws from; on, `results.txt` rescales the rates to every access of the window, as for [pruned targets](../../backends/rtl-reference.md#pruned-targets).
- **Caches.** PicoRV32 has none. openC906's template turns both L1 caches on (the D-cache from template 0.5.0): a load that hits the D-cache does not read the RAM, so a fault in data the cache already holds is masked, unless the line leaves the cache and is read again, where QEMU sees the fault at the next load. A dirty line written back over the fault erases it. A fault in code acts only when its line is next filled from the RAM, so a fault in a loop the I-cache already holds can be masked where QEMU executes it.

## A campaign

The template's memory campaign injects 20 single-bit flips into `.bss` of the Fibonacci benchmark. The benchmark and what counts as correct (the `result` array) come from `fibonacci.yaml`, which it includes:

```yaml
# campaigns/fibonacci/memory.yaml
include: fibonacci.yaml

campaign_name: fibonacci-memory
simulator_backend: qemu
seed: 7
num_injections: 20
num_workers: 1

target_types: [memory]
memory_start: .bss
memory_end: .bss
fault_model: single_bit_flip
injection_mode: icount
timeout: auto
output_dir: results
```

`target_types: [memory]` with `memory_start` and `memory_end` is the same as `fault: memory` with `section: .bss`. Run it from the template directory with `hfim run campaigns/fibonacci/memory.yaml`. At setup the log prints the resolved window on a line that starts with `Target memory range:`, with its size in bytes and the access size. Check that line before you read any results.

## What you see in the results

Each injection is one row of `injections.csv`. A row from a QEMU memory campaign on the same benchmark, in `icount` mode:

```text
injection_id,timestamp,instruction_count,target_type,target_name,original_value,faulty_value,bit_position,hit_instance,actual_pc,outcome,...
2,2026-09-16T12:46:43,942,memory,0x80000210,0x8,0x18,4,0,0x8000021e,sdc,...
```

- [`target_name`](../../reference/output-files.md#injectionscsv) `0x80000210` is the drawn address: 48 bytes into `result`, the low byte of `result[6]`.
- `original_value` `0x8` and `faulty_value` `0x18` are the byte before and after. `bit_position` `4` is the bit that flipped: `0x8 XOR (1 << 4) = 0x18`.
- `instruction_count` `942` is the instant: the fault was applied after 942 retired instructions.
- `outcome` `sdc` (silent data corruption) means the program finished normally but its result differs from the golden run. Here `sdc_details` reads `result[6]: expected 8, got 24`.

In this program the outcome depends on timing. A flip in an element the loop has not written yet is overwritten when the loop reaches it, so the run is `masked`: the result matches the golden run. A flip in an element already written either feeds the following numbers or, for the last ones, stays in `result` until the end; both give `sdc`. `result` holds data, not addresses or code, so a flip in it does not redirect the program. The five outcomes and how HFIM decides between them: [Fault classification](../fault-classification.md).

## Keys

| Key | Values | Default |
|---|---|---|
| `fault` | `memory` | |
| `target_symbol` | a data symbol name; also accepted as `target_variable` | |
| `section` | a section name, `.stack` or `.stack-live`; fills `memory_start` and `memory_end` | |
| `memory_start`, `memory_end` | an address or a section name | required unless `target_symbol` or `section` is set |
| `memory_access_size` | `1`, `2`, `4`, `8`: the width of a memory fault in bytes; the address is aligned to it and every backend writes it | `1` |
| `memory_random_fallback` | `true`: one word anywhere in DRAM (gem5 only) | `false` |
| `memory_per_core` | `true`: one slice of the window per hart (hardware thread), see [Multicore](../multicore.md#memory-per-core) | `false` |
| `prune_unread_memory` | `true`: leave out the accesses the golden never reads (RTL only) | `false` |

When `target_symbol` is set, it decides the window and `memory_start` and `memory_end` are not used. A memory campaign takes no `target_registers`: one campaign has one target family, and a key of another family is rejected at load.

## Limits

- A memory fault is applied once. The program can overwrite it right away, and then the run is `masked` even though the bit did flip. A fault held in place is a property of the fault model, not of the target: see [Stuck-at](../fault-models/stuck-at.md).
- With `memory_per_core`, the memory target must start at an address aligned to `memory_access_size`, so that each slice holds whole accesses. Otherwise the campaign stops before it runs.
- `.stack-live` in `icount` or `timer` mode needs the stack envelope from the golden run. OVP always records it. For such a campaign, a QEMU golden run first runs the program once with a breakpoint after every instruction that lowers the stack pointer and keeps the lowest value, which is exact. That run is not timed: the golden run after it runs without probes, so `timeout: auto` is unaffected. `hfim run` does this by itself and publishes the result as the golden run's envelope, `golden/<benchmark>/<golden key>/envelopes/<key>/envelope.json`. The golden run itself is the same one the other campaigns of the binary use, so a `.stack-live` campaign combines with them in `hfim sampling combine`. `hfim golden --sp-envelope` measures the envelope by hand. Every call that lowers the stack pointer is one probe stop. When GDB has Python, as the simulator images do, GDB handles each stop itself; otherwise hfim does, which is much slower. The probe run stops with an error after `--sp-probe-budget` seconds (default 1800, 30 minutes) and names the ways out: `breakpoint` mode, a smaller input, or a larger budget given to `hfim golden <benchmark> --config <campaign> --sp-probe-budget <seconds>`, whose envelope `hfim run` then reuses. A golden run without the exact envelope is refused at setup. A golden of core 1.18.0 or older that carries the envelope in its `trace.json` is still read. The gem5 and hardware golden runs do not, and such a campaign stops at setup with a message that `stack_sp_min` and `stack_sp_initial` are missing.
- `.stack-live` in `breakpoint` mode stops the injection when the stack pointer at the stop lies outside the reservation, which happens when the breakpoint fires before the startup code has set up the stack.
- An ELF with no `.stack` header and none of the symbol pairs above cannot use `.stack` or `.stack-live`; give the range with `memory_start` and `memory_end`.
- On OVP, `memory_random_fallback` is refused at setup.
- `.stack-live` with `num_cores` above 1 needs `breakpoint` mode and `stack_live_shared_reservation: {bottom: <symbol>, top: <symbol>, harts: [0, 1]}` on QEMU and OVP. It states that every hart runs on the one stack those symbols bound. If each hart has a stack of its own inside that region, the window of one hart would cover the stacks of others: give the range of one stack with `memory_start` and `memory_end` instead. A replayed faultlist names its addresses and needs no declaration.
- With several harts, the stack pointer that bounds the `.stack-live` window is that of the target hart (`target_core`) on QEMU, and that of the hart that reached the breakpoint on OVP. The same faultlist row can then name another address on each; replay the `injections.csv` of the first campaign to hit the same one.

See also: [QEMU backend](../../backends/qemu.md) · [Single-bit flip](../fault-models/single-bit-flip.md) · [Registers](registers.md) · [Configuration keys](../../reference/configuration-keys.md#target)
