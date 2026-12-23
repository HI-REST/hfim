# Flip-flops

RTL only. Fault models: single-bit flip, stuck-at. `fault: flop`.

A flop fault changes one bit of one state element of the CPU design itself: a flip-flop, or a word of a register file, named as the Verilog names it (`reg_pc`, `cpuregs[10]`, `x_cpu_top.x_aq_top_0.x_aq_core.x_aq_rtu_top.x_aq_rtu_retire.retire_vld`). This is the target of an upset in the core's logic, below the architecture: a pipeline register, a decoder flag, a CSR bit, a bus handshake. Only the [RTL backend](../../backends/rtl.md) runs the design, so only it has this family: on QEMU, gem5, OVP and hardware a campaign with `fault: flop` stops at load with `fault: flop exists only on simulator_backend: rtl`.

## How HFIM applies the fault

The package lists the design's state elements in its `targets.json` (every variable assigned with a non-blocking assignment, minus simulation-only registers; [Fault targets](../../backends/rtl-reference.md#fault-targets)). For each injection the campaign seed draws one bit, uniformly over every bit of the chosen elements, and one clock cycle, uniformly over the golden's window (the first fetch of `fim_init` to the cycle before the exit write). Right after the rising edge of that cycle the testbench writes the bit through VPI and reads it back; a readback that is not the fault is `infrastructure_failure`. A seeded draw leaves out the elements whose faults are masked by construction (dead with the build's parameters, never read by the golden): [Pruned targets](../../backends/rtl-reference.md#pruned-targets).

## A campaign

```yaml
# campaigns/sum/flop.yaml of hfim-template-picorv32-baremetal-rtl
include: sum.yaml
simulator_backend: rtl
seed: 42
num_injections: 200

fault: flop
target_elements: [all]
fault_model: single_bit_flip
injection_mode: icount            # the instant is a clock cycle
timeout: auto
output_dir: results
```

`target_elements` takes:

| Entry | Elements |
|---|---|
| `all` | every flip-flop and register-file word of the design (not its memories) |
| a name | that element: `reg_pc`, `cpuregs[10]`, an instance path, or a memory of the design |
| a register file | every word of it: `cpuregs` |
| a path glob | every element whose name matches: `*` any run of characters (dots too), `?` one; brackets are literal, so `cpuregs[*]` is every word and `*x_aq_lsu_top*` openC906's load-store unit |

An entry that names no element stops the campaign at setup with a sample of the names the design has.

From hfim-sim-rtl 0.7.0 openC906's memories are targets too, one per memory (`"kind": "memory"` with its `depth` and `family` in `targets.json`): the caches' tag arrays, the BHT, the JTLB and a few register arrays, which have no fault family of their own, are reached with a name or a glob (`"*icache_tag_array*"`), and a fault there is a bit of one word, drawn over every bit of every word; the row names the word, `<memory>[<index>]`. `all` stays the flip-flops, so an `all` campaign draws the faults it drew before. The L1 data arrays are [`fault: cache_l1i` and `cache_l1d`](cache-data.md#on-rtl).

## What you see in the results

A row of `injections.csv` has `target_type` `flop`, `target_name` the element's name, `bit_position` the bit, `instruction_count` and `cycle` the clock cycle, and `original_value` and `faulty_value` the element before and after the write. A row on the element that holds an ISA register (tagged `arch_reg` in `targets.json`) is also in `faultlist_qemu.csv` as a register fault on `xN`, for a QEMU replay ([RTL results](../../backends/rtl-reference.md#results)). Up to hfim 1.22 these rows had `target_type` `register`; the draw is the same, row for row.

## Keys

| Key | Values | Default |
|---|---|---|
| `fault` | `flop` | |
| `target_elements` | `all`, names, register files, path globs | required |
| `include_pruned_targets` | `true`, `false`, or a list of `dead_by_parameter`, `never_read` | `false` |

A flop campaign takes no `target_registers`, `bit_width` or `multi_bit_count`: the width is the element's, and the testbench writes one bit per fault.

## Limits

- One bit per fault, of an element of `targets.json`. Before hfim-sim-rtl 0.7.0 the cache, BHT and JTLB arrays of openC906 were not targets.
- A flip-flop is not an architectural register: a campaign on `all` measures the design, not the program's registers. For x1 to x31 by their ISA names, as on QEMU, use [`fault: register`](registers.md).

See also: [RTL backend](../../backends/rtl.md) · [Registers](registers.md) · [Memory](memory.md)
