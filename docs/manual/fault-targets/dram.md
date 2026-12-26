# DRAM

gem5 only; on `gem5-ruby` only the single-bit flip (see Limits). Fault models: `fault_model` is required but not used; `dram_error_model` decides which bits change. `fault: dram`.

DRAM (dynamic random-access memory) is the main memory behind the caches. Its errors have shapes that a single bit flip does not capture: one cell upset by a particle, a cluster of neighboring cells upset together, several cells of one row disturbed by activity on nearby rows, or a cell that leaks its charge and loses a stored 1. The `dram` target corrupts gem5's main memory with one of these shapes, chosen by `dram_error_model`, and can put a DRAM ECC (error-correcting code) in front of it.

An HFIM campaign runs your benchmark many times, with one fault per run, and compares each run with a fault-free golden run of the same program. A `dram` fault differs from a [memory](memory.md) fault in where it lands: not in a variable or section you name, but at a random byte anywhere in main memory.

![Main memory drawn as rows of bytes. One row is outlined; four bytes inside it are corrupted and the rows above and below are unchanged. One corrupted byte is expanded: bit 3 is flipped, so it now reads 0x22.](../../assets/figures/target-dram-light.svg#only-light)
![Main memory drawn as rows of bytes. One row is outlined; four bytes inside it are corrupted and the rows above and below are unchanged. One corrupted byte is expanded: bit 3 is flipped, so it now reads 0x22.](../../assets/figures/target-dram-dark.svg#only-dark)

The figure shows the `row` model, the one that touches more than one byte. The other models change bits inside a single byte.

## How HFIM applies the fault

Each injection fires at the instruction count the campaign draws for it. At that instant, gem5's fault injector picks one byte uniformly from the whole address range of main memory. The injector draws the address, the bits and the `row` count from gem5's random number generator, which it seeds for each injection from the campaign `seed` and the injection's number. Each injection of a campaign therefore draws its own address, and the same campaign run again draws the same ones. That range is all the memory gem5 gives the machine, so most of it holds nothing your program uses. The injector then applies the error model to that byte, or to its row, and lets the program continue.

The write goes straight into the memory's storage, below the caches. The program sees the change only when it next fetches that byte from main memory.

| `dram_error_model` | What changes | Bits counted |
|---|---|---|
| `none` (default) | the same as `single_bit` | 1 |
| `single_bit` | one random bit, 0 to 7, of the byte flips | 1 |
| `multi_bit` | `dram_multi_bit_count` adjacent bits of the byte flip; the lowest one is random, placed so that all of them fit in the byte | `dram_multi_bit_count` |
| `row` | the row is the block of `dram_row_size` bytes, aligned to that size, that holds the byte. Between 1 and 8 byte addresses are drawn inside it, and one random bit flips in each | number of bytes drawn |
| `retention` | one random bit of the byte is cleared to 0, as charge leaks away. If that bit was already 0, nothing changes | 1, or 0 when nothing changed |

`multi_bit` here is a burst of neighboring bits, unlike the `multi_bit_count` key of other targets, which draws independent bit positions. In `row`, the draws are independent, so the same byte can be drawn twice; if the same bit is drawn again, the second flip undoes the first.

## DRAM ECC

Server memory usually carries SECDED ECC (single error correct, double error detect): extra check bits that let the memory controller repair one wrong bit and notice two. With `dram_ecc_enabled: true`, gem5's injector applies that rule to each 64-bit word the fault touches:

```yaml
fault: dram
dram_error_model: row          # any value except none
dram_ecc_enabled: true
```

| Changed bits in the word | What happens | Line in `gem5_stderr.log` |
|---|---|---|
| 0 (a `retention` bit that was already 0, or a `row` bit drawn twice) | nothing | none |
| 1 | corrected: the word keeps its right value | `FIM-DRAM-ECC corrected bits=1 addr=0x<word>` |
| 2 | the word is written wrong, and the controller flags a read of it | `FIM-DRAM-ECC detected bits=2 addr=0x<word>` |
| 3 or more | the word is written wrong, and no read of it is flagged | `FIM-DRAM-ECC silent bits=<n> addr=0x<word>` |

One `row` fault can touch several words, and each has its own verdict. The draws are the same with ECC on or off, so two campaigns with the same seed compare the same faults with and without it.

A run with a `detected` word that ended wrong (`sdc`, `crash` or `timeout`) is `detected`: the program can only go wrong by reading that word, and the controller flags that read. A run that ended right stays `masked`, because gem5 does not say whether the program read the word. The `detected` rate is therefore a lower bound: a real controller also flags a read whose wrong value would not have changed the result. When the same fault also left a `silent` word, the wrong result may come from that one, so the outcome stays what the program did.

`dram_ecc_enabled: true` needs hfim-sim-gem5 23.9.0 or newer. With an older package the campaign stops before its first injection and names the installed version:

```text
dram_ecc_enabled: true needs hfim-sim-gem5 23.9.0 or newer (installed: 23.8.0), the first that corrects and detects DRAM errors; run `hfim sim install gem5` or remove dram_ecc_enabled
```

`dram_ecc_enabled` needs a `dram_error_model` other than `none`. Without one, the campaign is refused before it runs:

```text
dram_ecc_enabled acts only with a dram_error_model; this campaign sets none, so gem5 would ignore it.
```

## A campaign

The `nezha-c906-gem5` template has no DRAM campaign, but one fits next to its Fibonacci campaigns as `campaigns/fibonacci/dram.yaml`. The Fibonacci benchmark fills `result[64]` with the first 64 Fibonacci numbers, and `fibonacci.yaml`, which this file includes, sets the benchmark and compares `result` with the golden run:

```yaml
# campaigns/fibonacci/dram.yaml
include: fibonacci.yaml

campaign_name: fibonacci-dram
simulator_backend: gem5

seed: 7
num_injections: 10
num_workers: 1

fault: dram
fault_model: single_bit_flip   # required; the DRAM model decides the bits
dram_error_model: row
dram_row_size: 8192
dram_ecc_enabled: true

timeout: 120
output_dir: results
```

Run it from the repository root:

```bash
hfim run campaigns/fibonacci/dram.yaml
```

Each injection directory holds gem5's output in `gem5_stdout.log` and `gem5_stderr.log`. Look there for the message the injector prints when it arms the fault and, with ECC on, one verdict per word it changed. The values in angle brackets vary per run:

```text
FIMController: armed for dram injection at instruction <N> (target=dram, model=bit_flip, mask=0x<mask>)
FIM-DRAM-ECC corrected bits=1 addr=0x<word address>
```

The `dram` target does not use the `mask` in the first message or the `fault_mask` field of the report. HFIM passes no mask for this target, so gem5 also warns that it drew one itself; you can ignore that warning here.

## What you see in the results

The record of a DRAM fault is the `target` field of `injection_report.json`, in each `injection_NNNN/` directory. It holds the drawn address, the model and the bits counted; with ECC on, the bits that really changed. It reads `dram_ecc_corrected[0x<address>]` when ECC corrected every word the fault touched. These are the `target` fields of five gem5 runs of the injector on the `mmult` benchmark, one per model or setting, each injecting at instruction 500000. The `multi_bit` run used a count of 3, and the last run is `single_bit` with ECC on:

```text
dram[0x00000000032c5143,model=single_bit,bits=1]
dram[0x00000000032c5143,model=multi_bit,bits=3]
dram[0x00000000032c5143,model=row,bits=6]
dram[0x00000000032c5143,model=retention,bits=0]
dram_ecc_corrected[0x00000000032c5143]
```

For `row`, the address is the byte the row was found from; the bytes that changed inside the row are not listed. The five runs started from the same generator state, so they share one address; the injections of one campaign each draw their own. The `retention` run drew a bit that was already 0, so memory did not change and the run can only be `masked`.

In [`injections.csv`](../../reference/output-files.md#injectionscsv), a DRAM row has `target_type` and `target_name` both `dram`. `original_value` is `0x0` and `faulty_value` is the number of bits counted, copied from the report (`0x0` for an ECC-corrected fault). `bit_position` is the campaign's own draw and does not describe the fault. Read the address from the report.

The `outcome` column follows the usual rules. `masked` means the observed `result` matches the golden run; `sdc` (silent data corruption) means it differs and the benchmark did not report it; `crash` and `timeout` mean the program did not finish normally. Because the byte is drawn from all of main memory, a small program like Fibonacci rarely uses it, so expect mostly `masked`. The five outcomes and the order HFIM decides them in: [Fault classification](../fault-classification.md).

## Keys

| Key | Values | Default |
|---|---|---|
| `dram_error_model` | `none`, `single_bit`, `multi_bit`, `row`, `retention` | `none` |
| `dram_multi_bit_count` | 1 to 8, the bits flipped by `multi_bit`; set it only with that model | `2` |
| `dram_row_size` | row size in bytes for `row`; set it only with that model | `8192` |
| `dram_ecc_enabled` | `true` puts SECDED ECC over each 64-bit word; needs a model other than `none` and hfim-sim-gem5 23.9.0 | `false` |

Each of these keys is gem5 only. On another backend, a value other than the default is refused at load with an error that names the key and the backend. A count or row size set with the wrong model is refused too, for example:

```text
dram_multi_bit_count acts only with dram_error_model: multi_bit; this campaign uses row, so gem5 would ignore it.
```

## Limits

- You cannot aim a DRAM fault at a variable or a section. `section`, `memory_start` and `memory_end` are refused with `fault: dram`, and `target_symbol` is accepted but not used. To corrupt bytes your program uses, use [`fault: memory`](memory.md).
- Every DRAM fault is applied once. `fault_model` is accepted but not used, so `stuck_at_0` and `stuck_at_1` have no effect here, and `fault_persistence: permanent` is refused at load.
- The fault bypasses the caches. If the line is in a cache, the program keeps reading the cached copy, and a dirty line written back later overwrites the corrupted byte.
- A row is a block of physical addresses, not the device's real row, bank and column mapping. Neighbouring rows are never touched, so `row` does not model a disturbance that spreads from one row to the next.
- `dram_multi_bit_count` must be between 1 and 8, because the burst stays inside one byte. HFIM does not check this.
- With ECC on, `detected` counts only the runs that went wrong (see [DRAM ECC](#dram-ecc)), and the program does not get a trap on the flagged read.
- On `gem5-ruby` every DRAM fault is a `single_bit` flip without ECC. A `dram` campaign there that sets `dram_ecc_enabled: true`, or a `dram_error_model` other than `none` and `single_bit`, is refused at load.
- There is no DRAM ECC check-bit target. `fault: ecc_parity_dram` is refused at load, with a message that points to `fault: dram` and `dram_ecc_enabled`.

See also: [gem5 backend](../../backends/gem5.md) · [Memory](memory.md) · [DRAM error models](../fault-models/dram-error-models.md) · [Configuration keys](../../reference/configuration-keys.md#gem5-targets)
