# gem5 diagrams

Each diagram is the SimObject tree of one gem5 configuration for the XuanTie C906: every SimObject gem5 instantiates and every scalar parameter, generated from the `config.json` that gem5 writes into the injection directory. Open a file to see it at full size; the Ruby trees are up to 12,000 px wide, so use the browser zoom.

## Build specification

| Diagram | Shows |
|---|---|
| [C906 build spec](board_xuantie_c906_gem5build.svg) | the SE-mode system as `fim_system.py` and `board_builder.py` construct it: the parameters passed to `m5.instantiate()` and the port connections |

## Classic memory system

| Diagram | CPU | Memory | Used by |
|---|---|---|---|
| [Atomic + classic memory](board_xuantie_c906_gem5tree_atomic.svg) | `AtomicSimpleCPU` | `MemCtrl` + `DRAMInterface`, no caches | register and memory campaigns |
| [Timing + L1/L2 caches](board_xuantie_c906_gem5tree_timing.svg) | `TimingSimpleCPU` | L1/L2 `Cache` between CPU and `membus` | cache and ECC campaigns |
| [DRAMsim3 backend](board_xuantie_c906_gem5tree_dramsim3.svg) | `AtomicSimpleCPU` | DRAMsim3 in place of `MemCtrl` | `mem_backend: dramsim3` |
| [NVMain backend](board_xuantie_c906_gem5tree_nvmain.svg) | `AtomicSimpleCPU` | `NVMainMemCtrl` with its `nvmain_runtime.config` | `mem_backend: nvmain` |

## Ruby (MESI_Two_Level)

| Diagram | Memory below the directory |
|---|---|
| [Ruby](board_xuantie_c906_gem5tree_ruby.svg) | classic DRAM; `RubySystem`, L1 and L2 SLICC controllers, `RubySequencer`, directory, SimpleNetwork buffers |
| [Ruby + NVMain PCM](board_xuantie_c906_gem5tree_ruby_nvmain.svg) | NVMain PCM as main memory |
| [Ruby + NVMain DRAM cache](board_xuantie_c906_gem5tree_ruby_nvmain_drc.svg) | NVMain 3D DRAM cache |
| [Ruby + NVMain, datapath only](board_xuantie_c906_gem5tree_ruby_nvmain_datapath.svg) | the CPU to memory path, other SimObjects pruned |
| [NVMain inside `dir_cntrl0`](board_xuantie_c906_gem5tree_ruby_dir0_owns_nvmain.svg) | NVMain owned by directory 0 |
| [NVMain inside `dir_cntrl0`, full tree](board_xuantie_c906_gem5tree_ruby_dir0_owns_nvmain_full.svg) | the same, unpruned |
| [Hybrid NVM and DRAM](board_xuantie_c906_gem5tree_ruby_hybrid_nvm_dram.svg) | NVMain inside directory 0, DRAMsim3 in the system |
| [NVMain in directory and L2](board_xuantie_c906_gem5tree_ruby_l2_nvmain.svg) | NVMain in `dir_cntrl0` and in `l2_cntrl0`, DRAMsim3 in the system |

Ruby campaigns (`fault: ruby_*`) boot one of these trees. Parameters: [gem5 backend, Ruby](../gem5.md#ruby).

## Regenerating a diagram

From an HFIM checkout, pass the `config.json` from your gem5 run to the [diagram generator](https://github.com/HI-REST/hfim/blob/main/scripts/gen_simobj_diagram.py):

```sh
python3 scripts/gen_simobj_diagram.py /path/to/config.json -o tree.svg
```
