# QEMU parity controls for HFIM 1.15.4

These CSVs contain the 15 stable columns from two independent runs of the released core (tag `v1.15.4`, commit `697685052f42`). Both ran the same matrix-multiplication ELF on native `hfim-sim-qemu@9.2.4`, with machine `virt`, CPU `rv64`, five register injections and seed 42. Each file preserves injection order. The comparison ignores timestamp, execution time and error message.

| Register width | Release run directory | SHA-256 of original injections.csv |
| --- | --- | --- |
| 64 (default) | `mmult_riscv64_20261127_160401_267629` | `bcbf0541ce512fa9b3316956dc348c7d6e7b435525b048ef592f928822f49180` |
| 32 | `mmult_riscv64_20261127_160737_524552` | `8c24b90dd71347ce9c5387e9a338b279b08824e01d62a79245731cc5921876fc` |

The live pytest gate checks the benchmark digest, campaign key, simulator identity, core source digest, run time and output provenance. The control worker used QEMU executable SHA-256 `554f028ae30ae6ee969de342c5cfd50789c6bb8ceb1206ce4ffeb38f8607871f` and instruction-count plugin SHA-256 `44f290169d5e410ac144b3ff904b4b9b46c15cb73e054c899ab721cafa8ce572`. Verify those binary digests on the worker when preparing the campaign. A downloaded run records simulator resolution and artifact fingerprints.

The May 2026 comparison files under `tests/fixtures/qemu_mmult_baseline*` retain the earlier schema and outcomes as historical evidence. The 1.15.4 release controls define the forward regression check.

## Reconstruct the input records

`mmult-inputs.json` contains the ordered category, name and value triples from the native 64-bit release run above. The only fingerprint difference in the 32-bit release run was the explicit `injection_plan.bit_width` of `32`. The control builder first reproduces the original campaign keys for both widths, including all parent records. The CSVs and their comparison stay unchanged.

The current core records the default sampling with replacement explicitly. It omits the former absent `fim.yaml` entry for this template and uses measurement version 5 or 6. The intervening versions cover stack envelopes and gem5 streams, and version 6 the variable addresses of 32-bit ELFs. This register control uses none of them: its mmult ELF is 64-bit. Two native 9.2.4 descriptors occur in the archived and installed packages. The checker reconstructs their identities with the same three executable hashes and plugin hash, changing only the pinned package descriptor hash. It permits the older record format only with its original descriptor.

For each form, the expected build, golden, checkpoint and campaign are derived from the release fixture. Each fresh run and each contributing worker must supply the entire matching fingerprint set, parent references, full digests and short keys. A future record change needs an independent assessment. Do not copy candidate keys into the control.

The declared register pool, target types, fault model, timeout, seed, injection count, register width and injection mode must match the reconstructed controls, including their JSON types. Any additional plan parameter present must also agree. Campaign names and board paths are metadata. The fleet check reconstructs the complete CSV columns from the workers before comparing the roll-up. Only optional columns empty across all workers can disappear. Times and messages may vary between runs but must match their producer within a run.

Both sets of producer files must cover exactly indices 0001 through 0005. Each worker supplies the core CSV schema even for empty fields. The fleet metadata identifies the first worker as the reference and must show no differing indices.

The original registry copy of `hfim-sim-qemu/9.2.4/manifest.yaml` has SHA-256 `205fc40c2528a59133c4831935eebec453691093624f04158a508ed49fdc5f06`. The native package root's `manifest.yaml` has SHA-256 `a896d13017e9ef46fde8ae9ecc22bfa913700da468adfdfe52edc3eca1558112`. The latter can be verified independently in hfim-sim-qemu with `git show a719611f636e599e31d01ee0fa2be7fd20f2ccd0:manifest.yaml | sha256sum`. The original control uses measurement 3 with the registry descriptor. The current control uses measurement 5 or 6 with the installed descriptor and requires explicit boolean `sampling_with_replacement: true` in the run parameters. Both use the `virt` machine and `rv64` CPU. Each worker's start time must fall between the candidate commit and verification.
