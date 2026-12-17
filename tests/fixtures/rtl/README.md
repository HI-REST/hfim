# RTL backend test programs

- `sum.S`, `sum.hex`: RV32I, sums 32 words (155 = 0x9b) and writes the result and the end
  marker 0xC0FFEE to the testbench's MMIO words 0x10000000/0x10000004. Built with
  `riscv64-unknown-elf-gcc -march=rv32i -mabi=ilp32 -nostdlib -T link.ld` (link at 0x0), then
  `objcopy -O binary` and one little-endian word per line. Golden: 741 cycles.
  Registers: a0 accumulator, t0 pointer, t1 loop bound, s11 unused.
- `sum_riscv32.elf`, `sum_dmr_riscv32.elf`: the template's `sum` and `sum_dmr` (`src/`) with
  hfim-sdk's `fim_init`/`fim_exit`, RV32I. Checked in, so the tests need no toolchain;
  `./build.sh` rebuilds them byte for byte (HFIM_SDK_SRC names the hfim-sdk checkout). Golden of
  `sum`: 851 cycles, `fim_init` fetched at cycle 63, `result` at 0x2e4.
- `ebreak.hex`: one `ebreak` at the reset address; PicoRV32 traps on it.
