# Developers

For campaign setup and commands, see the [user manual](../manual/README.md).

| To do this | Read |
|---|---|
| Find which repository holds a piece of code | [Internals: repositories and packages](internals.md#repositories-and-packages) |
| Add a model, board, probe, transport or simulation engine | [Extending HFIM](extensions.md) |
| Follow a campaign from YAML to `injections.csv` | [Internals: campaign pipeline](internals.md#campaign-pipeline) |
| Change how QEMU injects | [Internals: QEMU injection](internals.md#qemu-injection) |
| Change the gem5 injector or rebuild gem5 | [Internals: gem5 injection](internals.md#gem5-injection) |
| Understand why a golden run was repeated or refused | [Internals: golden staleness](internals.md#golden-staleness) |
| Understand how an outcome is decided in code | [Internals: classification](internals.md#classification) |
| Reproduce a campaign exactly | [Internals: reproducibility](internals.md#reproducibility) |
| Know what the framework does not model | [Internals: known limitations](internals.md#known-limitations) |
| Install, update or administer a Server | [Server administration](server-administration.md) |
| Add or remove a Server account | [Server administration: accounts](server-administration.md#accounts) |

## Repositories

| Repository | Contains |
|---|---|
| [hfim](https://github.com/HI-REST/hfim) | the `hfim` command, the manual, the campaign engine, the classifier, `hfim server install` |
| [hfim-sim-qemu](https://github.com/HI-REST/hfim-sim-qemu) | QEMU build, the `icount_breakpoint` plugin, the Docker image |
| [hfim-sim-gem5](https://github.com/HI-REST/hfim-sim-gem5) | vendored nv-gem5 and NVMain, the FIM controller SimObject, gem5 config scripts |
| [hfim-sdk](https://github.com/HI-REST/hfim-sdk) | `build.sh`, `hfim.h`, `fim_init()` and `fim_exit()` |
| [hfim `server/`](https://github.com/HI-REST/hfim/blob/main/server/README.md) | the Gateway, the workers, the systemd units, the account scripts |
| `hfim-template-<board>` | one campaign starting point per board: `board.yaml`, startup code, benchmarks, campaigns |

See the [contribution guide](https://github.com/HI-REST/hfim/blob/main/CONTRIBUTING.md) for pull requests and documentation checks.
