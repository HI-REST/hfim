# TEMPLATE_BENCHMARK

Template for QEMU C906 simulation benchmarks.

## Usage

1. Copy this directory: `cp -r template my_benchmark` (or use `./scripts/new_benchmark.sh my_benchmark`)
2. Edit `main.c`: update the header and add your code
3. Build: `./sdk/build.sh benchmarks/my_benchmark`
4. Run: `./fim/scripts/fim.sh golden my_benchmark`

## Files

- `main.c` - Main benchmark code

A benchmark directory holds code only. What a campaign observes and where it
injects goes in a campaign file under `campaigns/`, which may `include:` a
file shared by every campaign of the benchmark.

## Available Modules

- common - Common utilities
- kernelsdk - Kernel SDK (stack, memory)
- ccu - Clock control (QEMU-patched)
- uart - UART output
- gpio - GPIO control
- interrupt - Interrupt handling
- virtualmemory - Virtual memory / MMU
