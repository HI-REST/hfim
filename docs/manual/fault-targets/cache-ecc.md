# Cache ECC check bits

gem5 only, single core. Fault models: single-bit flip, multi-bit. `fault: ecc_parity_l1d`, `ecc_parity_l1i`, `ecc_parity_l2`, with `cache_ecc_enabled: true`.

A cache that is protected by an error-correcting code (ECC) stores extra check bits next to its data. On every read, a decoder recomputes the code from the data, compares it with the stored check bits, and fixes or flags any difference. HFIM models the common scheme, SECDED (single error correct, double error detect): one wrong bit is corrected, two are detected.

The check bits sit in the same kind of memory cell as the data, so a particle strike can flip them too. An `ecc_parity_*` fault does exactly that: it flips a check bit and leaves the data alone. The data is still right, but the decoder sees a mismatch and acts on it.

As with every HFIM target, a campaign runs the program many times with one fault per run. Each run is compared with a fault-free golden run of the same program.

![An L1D line at 0x6e740 holds data byte 12, value 0x00, and the check bits that protect it. HFIM flips check bit 3 (mask 0x08); the data is untouched. On the next read the SECDED decoder takes the wrong check bit for a data error and flips data bit 4, so the CPU reads 0x10: ecc_false_correct.](../../assets/figures/target-cache-ecc-light.svg#only-light)
![An L1D line at 0x6e740 holds data byte 12, value 0x00, and the check bits that protect it. HFIM flips check bit 3 (mask 0x08); the data is untouched. On the next read the SECDED decoder takes the wrong check bit for a data error and flips data bit 4, so the CPU reads 0x10: ecc_false_correct.](../../assets/figures/target-cache-ecc-dark.svg#only-dark)

## How HFIM applies the fault

The campaign seed draws the instant, the bits to flip, the line and the byte of the line, from 0 to the line size minus 1. Bits are drawn from 0 to 7, because HFIM keeps the check bits of one byte as an 8-bit mask. The line is one of those that hold data at the injection instant, unless `cache_lines: all` is set, so the same row always hits the same line. If you set `cache_set` and `cache_way`, that slot is used instead; with only one of them, the seed draws the other.

HFIM does not write anything into the line. It records next to the line that the check bits of byte N are wrong by mask M. The decoder then acts on the next read that covers byte N. Each `fault` value picks the cache:

| `fault` | Cache | Per-level policy key | Note |
|---|---|---|---|
| `ecc_parity_l1d` | level-1 data cache (L1D) | `cache_ecc_policy_l1d` | loads and stores |
| `ecc_parity_l1i` | level-1 instruction cache (L1I) | `cache_ecc_policy_l1i` | instruction fetches |
| `ecc_parity_l2` | level-2 cache (L2) | `cache_ecc_policy_l2` | needs a board with an L2 |

HFIM does not model a particular Hamming code. The number of flipped check bits decides what the SECDED decoder does:

| Check bits flipped | Decoder action on read | gem5 log verdict | `outcome` |
|---|---|---|---|
| 1 (`single_bit_flip`) | flips one correct data bit in the value it returns | `false_correct` | `ecc_false_correct` |
| 2 (`multi_bit_count: 2`) | reports an error it cannot correct; the access returns an error response | `false_due` | `detected` |
| 3 or more | passes the data through unchanged | `checkbit_silent` | from the golden comparison, normally `masked` |

Under a `parity` policy, any read of the byte with an odd number of wrong bits reports an error (`parity_detected` for a data fault of `cache_l1d` and the others, `parity_check_false_due` for a check bit), and the row is `detected`. An even number of wrong data bits passes unseen (`parity_silent`), and the outcome comes from the golden comparison.

A real processor traps when the ECC reports an error it cannot correct. In gem5 the access returns an error response, and most CPU models stop the simulation on it, for example with ``Assertion `isResponse()' failed``. The row is `detected` whatever the program or gem5 does after that read. HFIM takes a stop of gem5 for the consequence of the detection only when the log shows the verdict first and then, as gem5's first failure, one that it raises only for an error response. On a full-system platform any other stop of the simulator stays an `infrastructure_failure`.

With one flipped check bit, the data bit that the decoder flips is `(byte offset + mask) mod 8`. In the figure, offset 12 and mask `0x08` give data bit 4, so the CPU reads `0x10` where the golden run read `0x00`. The figure uses the line and mask of the logged run in [A campaign](#a-campaign) and shows what a read of byte 12 would return; in that run the program never read it. The change is made in the value delivered to the CPU, not in the cache line. The wrong check bits stay in the array, so every later read of that byte is miscorrected the same way.

The fault can also end without being read:

- A store that overwrites the faulty byte erases the fault, and so does a new line filled in its place. The run is then compared with the golden run as usual.
- A store to another byte of the same 64-bit word erases a fault in the check bits, and one wrong data bit under SECDED, because the decoder corrects the word before the cache writes it back. More wrong bits stay. A store to another word of the line leaves the fault as it is. Before hfim-sim-gem5 23.9.0, a store to any byte of the line erased every fault.
- If the line is evicted before the byte is read, a row that would be `masked` becomes `latent_dirty` when the line was dirty (modified) at eviction, and `latent_clean` when it was not.
- If the run ends with the fault still in the cache and unread, a `masked` row becomes `latent_dirty` or `latent_clean` in the same way, from the dirty bit the line had when the fault was injected.
- If the faulty byte belongs to an output variable that is still in the cache when the run ends, HFIM compares the value that a load would return. A wrong value that the ECC does not see makes the row `sdc`.
- A row that ended `sdc`, `crash`, `timeout` or `detected` keeps that outcome: `cache_evicted_unread` then says that this cache never read the fault.

## A campaign

This campaign extends the fibonacci campaign of the `nezha-c906-gem5` template. Save it as `campaigns/fibonacci/ecc_parity_l1d.yaml`:

```yaml
include: fibonacci.yaml

campaign_name: fibonacci-ecc_parity_l1d

simulator_backend: gem5

seed: 7
num_injections: 20

target_types: [ecc_parity_l1d]
fault_model: single_bit_flip
cache_ecc_enabled: true

timeout: 120
output_dir: results
```

```bash
hfim run campaigns/fibonacci/ecc_parity_l1d.yaml
```

Each injection writes `injection_NNNN/gem5_stderr.log`. Two lines in it show where the fault went and how it ended. These are from a check-bit fault at instruction 2000 of fibonacci:

```text
src/mem/cache/base.cc:2839: info: FIM-ECC registered blkAddr=0x6e740 offset=12 mask=0x08 is_check_bit=1 ecc_enabled=1
src/mem/cache/base.cc:3038: info: FIM-ECC latent_dirty at 0x6e740 offset=12 mask=0x08 (end-of-sim drain; never read, never evicted)
```

`is_check_bit=1` confirms that the check bits were faulted, not the data. `ecc_enabled=1` confirms that the decoder is active. The second line is the verdict. Here the program never read byte 12 again, so the fault was still in the cache when the run ended.

## What you see in the results

Each run adds a row to [`injections.csv`](../../reference/output-files.md#injectionscsv). In this row:

- `target_type` is `ecc_parity_l1d` and `cache_level` is `l1d`.
- `set`, `way` and `block_offset` are the line and the byte whose check bits gem5 faulted. The run's `injection_report.json` names the same cell, for example `cache[set=29,way=0,off=12]`.
- `bit_position` is the check bit that was flipped (0 to 7).
- `original_value` is the data byte, and `faulty_value` is that byte XOR the mask. For a check-bit fault, the byte in the cache keeps `original_value`.
- `cache_ecc_engaged` is `True` when the decoder ran on the faulty byte and `False` when the fault left the cache unread. It stays empty when a write erased the fault first.
- `ecc_false_correct` is `True` when the decoder flipped a correct data bit, and `False` after any other check-bit verdict.
- `cache_ecc_detected_bits` is the number of flipped bits when the decoder reported an error it cannot correct.
- `cache_evicted_unread` is `True` when the fault left the cache, or the run ended, without a read of the byte.

`ecc_false_correct`, `latent_clean` and `latent_dirty` are values of their own in the `outcome` column, next to the five standard outcomes (`masked`, `sdc`, `detected`, `crash`, `timeout`). `ecc_false_correct` means the protection itself corrupted data that was correct. The two latent values mean the output was right and that cache never read the fault. The outcome table in `results.txt` lists only the standard outcomes but counts these rows in its `VALID` total, so its percentages add up to less than 100. The standard outcomes are defined in [Fault classification](../fault-classification.md#outcomes-outside-the-five).

Most rows of a small benchmark end latent. In ten check-bit faults injected with gem5 into the fibonacci and mmult benchmarks of `nezha-c906-gem5`, at instants spread over each run, eight ended `latent_dirty` and two `latent_clean`, and none was read. A check bit matters only if the program reads that exact byte before it writes the line or the line leaves the cache. To raise the chance of a read, use a benchmark that keeps re-reading its data, or pin the fault with `cache_set` and `cache_way` to a line you know the program uses.

## Keys

| Key | Values | Default |
|---|---|---|
| [`fault`](../../reference/configuration-keys.md#target) or `target_types` | `ecc_parity_l1d`, `ecc_parity_l1i`, `ecc_parity_l2` | required |
| [`cache_ecc_enabled`](../../reference/configuration-keys.md#gem5-targets) | `true` turns the decoder on | `false` |
| `cache_ecc_policy_l1d`, `cache_ecc_policy_l1i`, `cache_ecc_policy_l2` | `secded`, `parity`, `none` | inherit `cache_ecc_enabled` (SECDED) |
| `cache_ecc_scope` | `data` | `data` |
| `cache_set`, `cache_way` | integers inside the cache geometry | a line that holds data; with only one set, the other is drawn |
| `fault_model` | `single_bit_flip` | required |
| [`multi_bit_count`](../../reference/configuration-keys.md#fault-model) | `2` to `8` flips that many distinct check bits | `1` |
| `check_bit_fault` | set to `true` automatically for these targets | |

The per-level keys mix schemes in one machine. For example, parity on both L1 caches and SECDED on the L2:

```yaml
cache_ecc_enabled: true
cache_ecc_policy_l1d: parity
cache_ecc_policy_l1i: parity
cache_ecc_policy_l2: secded
```

## Limits

- **Single core only.** `cache_ecc_enabled: true` with `num_cores` above 1 is rejected at load: `cache_ecc_enabled=true is single-core only (num_cores=2)`. On several cores the coherence paths bypass the decoder.
- **Without ECC, nothing happens.** HFIM accepts an `ecc_parity_*` campaign with `cache_ecc_enabled: false`. The check bits are then inert: gem5 logs `ecc_off_checkbit`, the data reaches the CPU unchanged, and the run normally matches the golden run. A per-level policy other than `none` next to `cache_ecc_enabled: false` is rejected: `cache_ecc_policy_l1d='parity' requires cache_ecc_enabled=true`.
- **The run usually ends at a detection.** Most gem5 CPU models stop there instead of taking a trap, so a handler that would recover from the error is not exercised.
- **A check-bit fault does not leave the cache.** In a real chip a dirty line would be written back with its wrong check bits. gem5 writes back the data, which is right, and models no check bits in the next level, so the fault ends there. A fault in the data does go on: see [Cache data](cache-data.md#limits).
- **No tag ECC.** The ECC covers the data array only, so `cache_ecc_scope` takes only `data`; `tag` and `both` are refused at load. For faults in the tag array use `fault: cache_tag_parity`, on [Cache tags](cache-tags.md).
- **A stuck-at acts as a flip on check bits.** gem5 does not store the check bits, so their value is unknown: `stuck_at_0` and `stuck_at_1` count every drawn check bit as wrong. This holds from hfim-sim-gem5 23.9.0; an older package compares the stuck value with the data byte instead, so use `single_bit_flip` there.
- **An empty slot gets no check-bit fault.** If `cache_set` and `cache_way` name an invalid line, gem5 reports the fault against that empty line (`invalid` in the `injection_report.json` target), registers no check-bit fault and changes nothing the program can read. The run is classified by its output.
- **`ecc_parity_l2` needs an L2.** On a board without one, such as `nezha-c906-gem5`, gem5 stops at start with `FIMController: cache injection requires target_cache`.
- **No DRAM check bits.** `ecc_parity_dram` is refused at load: gem5 models no check bits for main memory. ECC on main memory (DRAM) is on [DRAM](dram.md#dram-ecc).

See also: [gem5 backend](../../backends/gem5.md) · [Cache data](cache-data.md) · [Multi-bit](../fault-models/multi-bit.md) · [Configuration keys](../../reference/configuration-keys.md)
