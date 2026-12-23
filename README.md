<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hfim-wordmark-dark.svg">
    <img src="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hfim-wordmark-light.svg" alt="HFIM, a HI-REST project" width="620">
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/hfim-cli/"><img src="https://img.shields.io/pypi/v/hfim-cli?color=127c8c&label=PyPI" alt="PyPI version"></a>
  <a href="https://pypi.org/project/hfim-cli/"><img src="https://img.shields.io/pypi/pyversions/hfim-cli?color=1d2340" alt="Python versions"></a>
  <a href="https://github.com/HI-REST/hfim/blob/main/LICENSE"><img src="https://img.shields.io/badge/licence-MIT-127c8c" alt="MIT licence"></a>
  <a href="https://hi-rest.github.io/hfim/"><img src="https://img.shields.io/badge/docs-manual-1d2340" alt="Manual"></a>
  <a href="https://hi-rest.github.io/hfim/backends/index.html"><img src="https://img.shields.io/badge/backends-QEMU%20%C2%B7%20gem5%20%C2%B7%20OVP%20%C2%B7%20RTL%20%C2%B7%20boards-e0a21b" alt="Backends: QEMU, gem5, OVP, RTL, boards"></a>
</p>

HFIM (Fault-Injection Manager) is an automated framework for early reliability assessment of embedded microprocessors, both single-core and multicore. It runs a program, flips bits in registers, memory, caches or deeper hardware structures at chosen instants, and classifies what each fault did to the result. Campaigns run on QEMU, gem5 and OVP, on the RTL of a CPU design compiled by Verilator (PicoRV32, openC906, four Rocket cores), or on a real board, and are reproducible from a seed.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hfim-architecture-dark.svg">
    <img src="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hfim-architecture-light.svg" alt="A campaign file goes to the HFIM controller, which records a golden run, draws a seeded fault list and injects each fault into QEMU, gem5, OVP, an RTL design under Verilator or a hardware board. Each run is classified as masked, sdc, detected, crash or timeout." width="100%">
  </picture>
</p>

## Quick start

You need Linux or macOS, Python 3.9 or newer, git and a running Docker. The PyPI package is `hfim-cli`; the command it installs is `hfim`. The RTL backend also needs a host cross compiler, `riscv64-unknown-elf-gcc` (Debian's `gcc-riscv64-unknown-elf`); PicoRV32 builds with `--arch riscv32` and needs its `rv32i/ilp32` multilib.

With [pipx](https://pipx.pypa.io/) (`sudo apt install pipx` or `brew install pipx`, then `pipx ensurepath`):

```sh
pipx install hfim-cli
```

Without pipx, in a virtual environment of its own (on Debian and Ubuntu this needs `sudo apt install python3-venv`). Current Debian, Ubuntu and Homebrew Pythons refuse a plain `pip install` outside one:

```sh
python3 -m venv ~/.hfim
~/.hfim/bin/pip install hfim-cli
echo 'export PATH="$HOME/.hfim/bin:$PATH"' >> ~/.bashrc    # ~/.zshrc on macOS; then open a new terminal
```

Then:

```sh
hfim init                                # pick a board template; installs its simulator and SDK
cd nezha-c906-qemu
hfim run campaigns/fibonacci/register.yaml
hfim report                              # HTML report of the latest campaign
```

`hfim init` lists the templates and asks for a folder; `hfim init nezha-c906-qemu my-campaigns` does the same without asking.

`hfim doctor` reports what the machine can run and the command for anything missing. The full walkthrough is in the [manual](https://hi-rest.github.io/hfim/#install).

## What it can do

| | QEMU | gem5 | OVP | RTL | Board |
|---|:---:|:---:|:---:|:---:|:---:|
| Registers, integer and float | ✓ | ✓ | ✓ | integer (also of each of rocket4's four cores) | ✓ |
| Memory: variable, section, address range, stack | ✓ | ✓ | ✓ | ✓ | ✓ |
| Caches: L1D, L1I, L2 data and tags, ECC check bits | | ✓ | | L1D and L1I data (openC906) | |
| DRAM error models, DRAM ECC, NVM tag store | | ✓ | | | |
| Pipeline: ROB, LSQ, rename map, physical registers, branch predictor, TLB | | ✓ | | | |
| Coherence state, Ruby MSHR, TBE, directory and message buffers | | ✓ | | | |
| Flip-flops of the CPU design and openC906's memories, at a clock cycle | | | | ✓ | |
| Time per injection | about 0.7 s | about 3.5 to 60 s | | about 0.016 s (PicoRV32); about 1.3 s (openC906, four workers) | |

How each time per injection was measured:

- QEMU: `mmult` on QEMU virt rv64, native, local, one worker, 200 register injections, mean of the rows that end on their own. A hang runs to the campaign's `timeout` (30 s there).
- gem5: the simulator's time per injection (`execution_time`), median of each campaign, on the Allwinner D1 full system, hfim-sim-gem5 23.0, docker, local, one worker: about 3.5 s for `mmult` with TMR (2000 injections), 20 to 60 s for a small CNN (100 injections).
- RTL: `sum` on PicoRV32, hfim-sim-rtl 0.6.0, native, Server, one job per injection, 200 injections, mean `execution_time`: 0.016 s. `mmult` on openC906, hfim-sim-rtl 0.7.0, native, local, four workers, 200 injections: 1.3 s, the campaign's wall time divided by 200 (`Duration` 267 s); the rows' times added (`Injection time`) divided by 200 give 3.4 s, and one row alone takes 2.3 s on average, leaving out the four hangs (52 to 58 s each).
- OVP and boards: no measurement on record with its benchmark.

Fault models: single-bit flip, multi-bit, stuck-at-0 and stuck-at-1, permanent faults on gem5, OVP and RTL, and exact replay of a fault list from CSV. Every injection ends as `masked`, `sdc`, `detected`, `crash` or `timeout`. See [fault targets](https://hi-rest.github.io/hfim/manual/fault-targets/index.html), [fault models](https://hi-rest.github.io/hfim/manual/fault-models/index.html) and [fault classification](https://hi-rest.github.io/hfim/manual/fault-classification.html).

## Examples

The [RV64 QEMU starter](https://github.com/HI-REST/hfim/blob/main/starters/virt-rv64-qemu/README.md) includes a Fibonacci benchmark and a motor controller. The controller exchanges samples with a separate plant process that you can replace with your own model.

## Documentation

- [Manual](https://hi-rest.github.io/hfim/): install, configure and run campaigns, read the results
- [Backends](https://hi-rest.github.io/hfim/backends/index.html) and [boards](https://hi-rest.github.io/hfim/boards/index.html): what each simulator and board supports
- [Reference](https://hi-rest.github.io/hfim/reference/index.html): every configuration key and output file
- [Server](https://github.com/HI-REST/hfim/blob/main/server/README.md): an optional queue and worker fleet for campaigns too long for one machine

## Contributing

See the [contributor guide](https://github.com/HI-REST/hfim/blob/main/CONTRIBUTING.md) for setup and tests, or the [extension guide](https://hi-rest.github.io/hfim/developers/extensions.html) to add a board, probe, model or connector. Report security issues as described in [SECURITY.md](https://github.com/HI-REST/hfim/blob/main/SECURITY.md).

## Contributors

- [Sergio Cuenca Asensi](https://es.linkedin.com/in/sergio-cuenca-asensi-1a33b29)
- [Alejandro Serrano Cases](https://es.linkedin.com/in/alejandro-serrano-cases)
- [Enrique Abma Romero](https://es.linkedin.com/in/enrique-abma-romero)
- [Maxim IJzelendoorn](https://es.linkedin.com/in/maxim-ijzelendoorn)

## Licence and citation

HFIM's original software is available under the [MIT License](https://github.com/HI-REST/hfim/blob/main/LICENSE). Bundled components have their own [third-party notices](https://github.com/HI-REST/hfim/blob/main/THIRD_PARTY_NOTICES).

If you use HFIM in a publication, please [cite HI-REST](https://github.com/HI-REST/hfim/blob/main/CITATION.cff) and include the release or commit you used.

<p align="center">
  <a href="https://github.com/HI-REST">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hi-rest-logo-dark.svg">
      <img src="https://raw.githubusercontent.com/HI-REST/hfim/main/docs/assets/hi-rest-logo.svg" alt="HI-REST" width="140">
    </picture>
  </a>
</p>
