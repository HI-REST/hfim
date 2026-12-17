# RTL backend test programs

- `sum.S`, `sum.hex`: RV32I, sums 32 words (155 = 0x9b) and writes the result and the end
  marker 0xC0FFEE to the testbench's MMIO words 0x10000000/0x10000004. Built with
  `riscv64-unknown-elf-gcc -march=rv32i -mabi=ilp32 -nostdlib -T link.ld` (link at 0x0), then
  `objcopy -O binary` and one little-endian word per line. Golden: 741 cycles.
  Registers: a0 accumulator, t0 pointer, t1 loop bound, s11 unused.
- `ebreak.hex`: one `ebreak` at the reset address; PicoRV32 traps on it.
