# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

RVCC ?= riscv64-unknown-elf-gcc
CFLAGS = -march=rv64gc -mabi=lp64d -mcmodel=medany -O1 -g -nostdlib -nostartfiles -ffreestanding
all: rig_bench.elf rig_bench_all.elf
rig_bench.elf: start.S bench.c link.ld
	$(RVCC) $(CFLAGS) -T link.ld start.S bench.c -o $@
# Every hart calls progress()
rig_bench_all.elf: start.S bench.c link.ld
	$(RVCC) $(CFLAGS) -DPROGRESS_ALL_HARTS -T link.ld start.S bench.c -o $@
clean:
	rm -f rig_bench.elf rig_bench_all.elf
