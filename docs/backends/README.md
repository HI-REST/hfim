# Backends

A backend is the simulator, or the board, that runs the program.

| Backend | Injects into | Time per injection | Page |
|---|---|---|---|
| QEMU | registers, memory | 1 to 3 s | [qemu.md](qemu.md) |
| gem5 | registers, memory, caches, DRAM, NVM, pipeline, coherence | 10 to 60 s | [gem5.md](gem5.md) |
| OVP | registers, memory, control and status registers (CSRs) | about 3 s (one full run from reset per injection) | [ovp.md](ovp.md) |
| RTL | flip-flops and register-file words of a CPU design (PicoRV32), at a clock cycle | about 0.35 s (one container per injection; several workers run in parallel) | [rtl.md](rtl.md) |
| Hardware | registers, memory on a real board | about 13 s on the PolarFire SoC Discovery Kit | [hardware.md](hardware.md) |

Use QEMU unless the target exists only in gem5. OVP (Open Virtual Platforms) is the Imperas simulator; it needs the OVP/Imperas SDK and license, which HFIM does not ship, and it is the only backend for CSR faults. RTL runs the Verilog of the core in a Verilator testbench in Docker; it is the backend for faults in the core's own flip-flops. Each simulator needs a benchmark built for its execution environment.

The SimObject trees of the gem5 configurations are in [gem5 diagrams](gem5-diagrams/README.md).
