| Outcome | Program finished | Output correct | Condition |
|---|---|---|---|
| `masked` | yes | yes | observable state identical to the golden run |
| `sdc` | yes | no | observable state differs, no error reported |
| `detected` | yes | no | the benchmark's own check reported the error (`fim_exit(1)`) |
| `crash` | no | | exit code above 1, CPU exception, or a crash pattern on the console |
| `timeout` | no | | time limit or instruction limit exceeded |
