# User manual

The manual explains how to describe, run and read an HFIM fault injection campaign: a series of runs of one program, each with one fault, compared with a fault-free golden run.

If you are new to HFIM, read it in this order: [Campaign configuration](campaign-configuration.md), then the [Fault targets](fault-targets/README.md) chapter up to [Memory](fault-targets/memory.md), then the [Fault models](fault-models/README.md) chapter up to [Single-bit flip](fault-models/single-bit-flip.md), then [Fault classification](fault-classification.md) and [Running campaigns](running-campaigns.md). That path covers a complete register or memory campaign from the file to the results. Choose the other pages when you need them. The navigation follows the same order, so the Next link at the bottom of each page continues the path.

| Page | Covers |
|---|---|
| [Campaign configuration](campaign-configuration.md) | the campaign file, seed, number of injections, injection time |
| [Fault targets](fault-targets/README.md) | one page per target: registers, flip-flops (RTL), CSRs, memory, caches, DRAM, NVM, pipeline structures, coherence |
| [Fault models](fault-models/README.md) | one page per model: single-bit flip, multi-bit, stuck-at, combinations, DRAM error models |
| [Fault classification](fault-classification.md) | outcomes and the method that decides each |
| [Statistical sampling](statistical-sampling.md) | stopping a campaign at a margin, zone weights, combining campaigns |
| [Running campaigns](running-campaigns.md) | local, parallel workers, batches, checkpoints, server, replaying exact faults |
| [Writing a benchmark](writing-a-benchmark.md) | `fim_init`, `fim_exit`, what a correct run produces, building |
| [Multicore](multicore.md) | choosing the hart, memory per core, clusters |
| [Use another simulator](another-simulator.md) | simulator versions and board compatibility |
| [Updating](updating.md) | HFIM, the template, the simulator and the SDK |
| [Uninstalling](uninstalling.md) | removing what hfim installed, on a computer and on a Server |
