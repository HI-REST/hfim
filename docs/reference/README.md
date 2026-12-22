# Reference

See the [user manual](../manual/README.md) for worked examples.

| Page | Contents |
|---|---|
| [Commands](commands.md) | common commands and their options |
| [Configuration keys](configuration-keys.md) | every campaign key, with type, default and backend |
| [Output files](output-files.md) | result files and CSV columns |
| [Glossary](glossary.md) | the terms these pages use |

Three entries in the generated 1.15.4 configuration table need clarification:

- [Parallel workers](../manual/running-campaigns.md#parallel-workers): `num_workers` applies to local QEMU, gem5 and RTL campaigns.
- [Checkpoints](../manual/running-campaigns.md#checkpoints): `checkpoint.recycle_every` restarts the campaign coprocess after N completed injections. Zero disables the restart.
- [Hardware parameters](../backends/hardware.md#parameters): `hardware_trigger` accepts `pc` and `time`. It defaults to `pc` in breakpoint mode and `time` otherwise.
