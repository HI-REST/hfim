# QEMU parity controls for HFIM 1.15.4

These CSVs contain the 15 stable columns from two independent runs of the released core (tag `v1.15.4`, commit `697685052f42`). Both ran the same matrix-multiplication ELF on native `hfim-sim-qemu@9.2.4`, with machine `virt`, CPU `rv64`, five register injections and seed 42. Each file preserves injection order. The comparison ignores timestamp, execution time and error message.

| Register width | Release run directory | SHA-256 of original injections.csv |
| --- | --- | --- |
| 64 (default) | `mmult_riscv64_20261127_160401_267629` | `bcbf0541ce512fa9b3316956dc348c7d6e7b435525b048ef592f928822f49180` |
| 32 | `mmult_riscv64_20261127_160737_524552` | `8c24b90dd71347ce9c5387e9a338b279b08824e01d62a79245731cc5921876fc` |

The live pytest gate checks the benchmark digest, campaign key, simulator identity, core source digest, run time and output provenance. The control worker used QEMU executable SHA-256 `554f028ae30ae6ee969de342c5cfd50789c6bb8ceb1206ce4ffeb38f8607871f` and instruction-count plugin SHA-256 `44f290169d5e410ac144b3ff904b4b9b46c15cb73e054c899ab721cafa8ce572`. Verify those binary digests on the worker when preparing the campaign. A downloaded run records simulator resolution and artifact fingerprints.

The May 2026 comparison files under `tests/fixtures/qemu_mmult_baseline*` retain the earlier schema and outcomes as historical evidence. The 1.15.4 release controls define the forward regression check.
