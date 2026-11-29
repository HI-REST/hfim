# Working on HFIM

Use a feature branch and open a pull request. See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, the offline tests and how to request review. Follow the local instructions under [fim/core](fim/core/AGENTS.md) and [fim/campaigns](fim/campaigns/AGENTS.md) when editing those directories.

A campaign without `simulator_backend` selects QEMU. Keep gem5 imports lazy so a QEMU installation can run independently. Both controllers use `fim/core/fault_models.py` for seeded fault arithmetic. Preserve existing configurations, result formats and replay behavior. The [core contracts](docs/contributing/core-contracts.md) describe these interfaces.

## Live QEMU verification

Submit live campaigns through `hfim run --on` to a configured server. For a change affecting QEMU results, use the [1.15.4 release controls](tests/fixtures/qemu-1.15.4/README.md). Run the native mmult campaign on the candidate with seed 42 and five injections at each of the two register widths. Fetch both result directories, then run:

```sh
HFIM_QEMU_PARITY_RESULTS=/path/to/64-bit/run \
HFIM_QEMU_PARITY_RESULTS_32=/path/to/32-bit/run \
python -m pytest -s tests/test_backend_parity.py::test_qemu_unchanged
```

Record the candidate commit, both campaign IDs and the comparison result. If you lack a server, report the offline results in the PR and identify the pending live check for a maintainer.
