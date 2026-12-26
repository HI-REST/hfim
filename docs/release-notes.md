# HFIM release notes

## hfim 1.27.0

### Results that can change

- On OVP, RTL and hardware, a program that reaches `fim_exit` with a code other than 0 or 1 counts as a crash. In the published PicoRV32 `sum` example with 200 injections, row 74 exited with code 16. The corrected totals are **173 masked and 12 crashes**. See the [RTL changelog](backends/rtl-changelog.md) for how to check old results.
- On OVP, a read, write or instruction fetch outside accessible memory counts as a crash when OVP reports a privilege or abort exception after a verified injection. Other simulator stops can still be excluded.
- A lost board connection or a lost debugger link without a program verdict counts as `infrastructure_failure`. So does an RTL run that exits with code 0 when a pending store leaves the result incomplete. These rows are excluded from the outcome rates.
- On AArch64 QEMU, HFIM reads the signed argument at entry to `fim_exit`, before shutdown overwrites it. Keep the symbol in the ELF. Without it, use `detection_string` for detection. QEMU's process status alone cannot tell you the guest's exit code.

### Campaigns to check before upgrading

- Set `cache_ecc_scope` to `data`. On gem5, `fault_persistence: permanent` requires a register target and `stuck_at_0` or `stuck_at_1`.
- QEMU and hardware reject Arm floating-point register targets. Hardware runs one worker at a time and rejects `num_workers` above 1.
- QEMU rejects `icount` if the golden reports more than one vCPU. Use breakpoint mode. For multi-hart `.stack-live`, also declare `stack_live_shared_reservation` with the boundary symbols and harts.
- Enable `record_at_injection` only on QEMU. With QEMU in Docker, `auto_registers` needs a matching `objdump` in the simulator manifest. Otherwise list the registers explicitly. hfim-sim-qemu 9.2.5 provides RISC-V and AArch64 paths in `objdump_by_arch` and keeps the single RISC-V `objdump` path for older clients.

### gem5

- `dram_ecc_enabled` requires hfim-sim-gem5 23.9.0 or later. That release checks each 64-bit DRAM word separately.
- Parity and uncorrectable ECC detections count as detected even when the detection stops gem5. An unread eviction can split a masked result into a latent outcome without hiding a crash, timeout or wrong result. A stuck-at that finds the bit already at its requested value counts as masked.
- A store to another word preserves a cache fault. Dirty writeback carries the affected data. In syscall emulation the final dump sees what a load would read. Losing a dirty bit can now count as masked if the correct data stays in cache until the end.
- `injections.csv` records the actual `set` and `way` when gem5 reports them, plus `block_offset` for data and check bits.

### Builds and reports

- In a template using the SDK, `hfim build` uses the pinned simulator package's compiler and image as `hfim run` does. `hfim doctor` reports a missing compiler.
- Format 3 of `marker_readback.csv` adds the one-based `injection_id`, including on read errors. The gem5 YAML key `checkpoint_dir` is documented as unused. Campaigns can still make and restore their own checkpoints.
- The corrected sample size table gives a worst-case margin of about ±2.9 percentage points at 99% confidence for 2,000 independent draws.
- `hfim-tcp` keeps the closing worker's summaries, including RTL rates over all bits after pruning.

### hfim-server 1.7.18

- Server submissions reject an `output_dir` outside the repository. The public port blocks the legacy `/v1/campaigns` routes. On the local socket members can access only their own campaigns. A local root administrator can still act for another member.
- Queued work can resume after a worker or gateway crash. By default a job gets five delivery attempts. The next delivery marks it failed. Set `FIM_MAX_DELIVERIES` to change the limit.
- `hfim server update` disables accounts removed from the plan. On native servers a release change restarts the configured public endpoint.
- Before updating, check whether the old endpoint unit created a real `/etc/fim` directory. HFIM refuses that layout. Inspect its contents, preserve anything needed and move that directory aside before retrying. Leave `/etc/hfim` and the relative symlink `/etc/fim -> hfim` in place.
