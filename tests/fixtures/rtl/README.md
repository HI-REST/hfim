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
- `sum_riscv64.elf`: the same `sum` for the openC906 design (hfim-sim-rtl 0.4.0, arch riscv64),
  built as hfim-sdk builds `--arch riscv64` (rv64imafdc, lp64d, medany) with the
  c906-baremetal-rtl template's startup (`src/start_rv64.S`, I-cache on) and linker script
  (`src/link_rv64.ld`, RAM at 0x80000000); `./build.sh` rebuilds it byte for byte. Golden: 1699 (1702 before hfim-sim-rtl 0.8.0)
  cycles, 200 instructions, `fim_init` (0x80000070) fetched at cycle 1142, `result` at 0x80000250.
  Registers: a3 (x13) accumulator, a4 (x14) pointer, a2 (x12) loop bound.
- `sum_dcache_riscv64.elf`: that `sum` with the D-cache on too (`src/start_rv64_dcache.S`, MHCR
  0x7F: IE, DE, WA, WB, RS, BPE, BTB, as the boot firmware of real C906 parts writes it); the
  store of `result` stays in a dirty D-cache line to the end. `./build.sh` rebuilds it byte for
  byte.
- `golden_sum_dcache_c906_0.7.0.json`: the record hfim-sim-rtl 0.7.0's `hfim-rtl-c906` prints
  for it (`--max-cycles 100000 --init-addr 0x80000070 --observe 0x80000250:4 --cache-trace
  --sp-min --ram-trace`): `observed` reads `result` from the RAM, 0 where the program stored 155,
  and the D-cache line trace shows the 4 lines it fills (the first at cycle 1129).
- `golden_evict_c906_0.8.0.json`: hfim-sim-rtl 0.8.0's golden of its `tests/c906/evict_mhcr7f.elf`
  (`--max-cycles 300000 --init-addr 0x8000003c`, `--observe` the 8 bytes at `0x80001000 + 4096 k`,
  k 0 to 7, `--mhcr-trace`): its last store is still in the store buffer at the end and applied
  to `observed` (`observed_pending`: 1 store, 0 unready, 0 unordered).
- `rocket4_stub_riscv64.elf`: the symbols an RTL campaign on rocket4 (hfim-sim-rtl 0.9.0)
  resolves (`fim_init`, `fim_exit`, `test_thread`, `z_fatal_error`, `result`, `fim_cpu_hart`),
  linked at 0x81200000 with its entry there as zephyr_pi is (`src/rocket4_stub.S`,
  `src/link_rocket4.ld`); not meant to run: the unit tests (`tests/test_rtl_multicore.py`)
  answer for the testbench with records that follow PROTOCOL.md. `./build.sh` rebuilds it.
