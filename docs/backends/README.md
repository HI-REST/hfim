# Backends

A backend is the simulator, or the board, that runs the program.

| Backend | Injects into | Time per injection | Page |
|---|---|---|---|
| QEMU | registers, memory | about 0.7 s (`mmult` on QEMU virt rv64, native, local, one worker, 200 injections, mean of the rows that end on their own; a hang runs to the campaign's `timeout`) | [qemu.md](qemu.md) |
| gem5 | registers, memory, caches, DRAM, NVM, pipeline, coherence | about 3.5 s (`mmult` with TMR, 2000 injections), 20 to 60 s (a small CNN, 100 injections): the simulator's time per injection, median of each campaign, Allwinner D1 full system, hfim-sim-gem5 23.0, docker, local, one worker | [gem5.md](gem5.md) |
| OVP | registers, memory, control and status registers (CSRs) | one full run from reset per injection; no recorded measurement | [ovp.md](ovp.md) |
| RTL | flip-flops, integer registers x1 to x31 and memory of a CPU design (PicoRV32 or openC906), and openC906's L1 instruction and data caches, at a clock cycle | about 0.016 s (`sum` on PicoRV32, hfim-sim-rtl 0.6.0, native, Server, one job per injection, 200 injections, mean `execution_time`); about 1.3 s (`mmult` on openC906, hfim-sim-rtl 0.7.0, native, local, four workers, 200 injections, the campaign's wall time / 200; the rows' times added / 200 are 3.4 s, and one row alone 2.3 s on average without the four hangs of 52 to 58 s) | [rtl.md](rtl.md) |
| Hardware | registers, memory on a real board | one board runs one injection at a time; no recorded measurement | [hardware.md](hardware.md) |

Use QEMU unless the target exists only in gem5. OVP (Open Virtual Platforms) is the Imperas simulator; it needs the OVP/Imperas SDK and license, which HFIM does not ship, and it is the only backend for CSR faults. RTL runs the Verilog of the core in a Verilator testbench, in Docker or as a native install, one testbench per worker that takes the faults one after another; it is the backend for faults in the core's own flip-flops and memories. Each simulator needs a benchmark built for its execution environment.

The SimObject trees of the gem5 configurations are in [gem5 diagrams](gem5-diagrams/README.md).
