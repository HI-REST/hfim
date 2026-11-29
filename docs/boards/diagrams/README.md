# Board diagrams

SoC block diagrams with the parts HFIM can inject into marked.

| Diagram | Board |
|---|---|
| [XuanTie C906](board_xuantie_c906.svg) | T-Head C906, RV64 in-order, one core; the core of the [Nezha C906 template](../nezha-c906.md) |
| [Raspberry Pi 5](board_raspberry_pi_5.svg) | Broadcom BCM2712, four Arm Cortex-A76 cores; no HFIM template |

The C906 diagram predates the gem5 cache ECC and DRAM targets. The complete list of targets is [Fault targets](../../manual/fault-targets/README.md); the gem5 configurations are in [gem5 diagrams](../../backends/gem5-diagrams/README.md).
