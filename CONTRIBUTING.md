# Contributing to HFIM

Everyone taking part in HFIM follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Choose a repository

This repository holds the `hfim` command, the campaign engine, the fault models, result classification, the manual in `docs/` and the optional server in `server/`. Simulators, the SDK, probes and board templates each have their own repository; the [repository list](docs/README.md#where-the-code-lives) names them.

Bug fixes, documentation corrections and examples can go straight to a pull request. For a new simulation engine, a change to the results schema or a breaking interface change, open an extension proposal first. Explain the experiment you want to run, the interface you need and what would demonstrate success.

## Add a simulator, probe or template

A lab can publish its own simulator package, probe or board template from its own repository. The [extension guide](docs/developers/extensions.md) describes the package names, the `manifest.yaml` metadata (kind, version, compatible HFIM versions, license), prebuilt simulator images and how a package becomes installable by name. To list it for everyone, open a pull request to [hfim-index](https://github.com/HI-REST/hfim-index) with one YAML entry; its README describes the format.

To propose a shared example, such as a plant model connected over serial, describe the startup handshake, timing, shutdown and one observable that another lab can reproduce. Include the source and redistribution terms for any assets you propose to ship.

## Make and check a change

From the repository root, with Python 3.9 or newer:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -q
```

The editable install includes the test dependencies. To check just the shared fault models, run `python -m pytest -q tests/test_fault_models.py`. A change under `server/` also runs that package's tests:

```sh
python -m pip install -e server
(cd server && python -m pytest -q)
```

Some tests need a simulator or a board and skip without one. Tests that compile a RISC-V benchmark need `riscv64-unknown-elf-gcc` on `PATH`. Tests that read a simulator package's own source look for a checkout of that package: `HFIM_SIM_GEM5_SRC` names the hfim-sim-gem5 checkout and `HFIM_SIM_OVP_SRC` the hfim-sim-ovp checkout. Without the variable, they look next to this repository, for example `../hfim-sim-ovp`. The OVP tests skip when they find no checkout.

The live provision tests (`tests/provision/live`) and the loopback tests (`tests/remote/loopback`) install a Server as root and wipe the one already on the machine: the `fim-*` containers, compose projects and accounts, and `/etc/hfim`, `/opt/hfim`, `/srv/hfim` and `/var/lib/hfim`. Never run them on a real Server. Run them in the Test Host, a disposable container that `tests/provision/live/run-in-host.sh` builds and starts:

```sh
tests/provision/live/run-in-host.sh pytest tests/provision/live
tests/provision/live/run-in-host.sh pytest tests/remote/loopback
```

They also need the file `/etc/hfim-disposable-host`, owned by root and writable by nobody else, which the Test Host image creates. Without it they skip and say what they would delete, and `reset_server()` raises before its first command; an environment variable does not replace it. A Test Host started from an older image has no marker: run again with `HFIM_TEST_RESET=1`. To use another machine you are willing to wipe, mark it as root with `install -m 0644 -o root -g root /dev/null /etc/hfim-disposable-host`.

Every new source file starts with the project's license header, in the comment syntax of the file:

```python
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
```

`reuse lint` checks that every file carries copyright and license information. Files that cannot hold a comment are covered by `REUSE.toml`.

## Open a pull request

Open a pull request from a branch in your fork. Describe one change and include the command you ran and its result. For a campaign, give the simulator version, configuration and seed. Flag any change to existing configurations or output. For new dependencies or assets, include the source and license.

If a check needs equipment you cannot access, identify the board or simulator and the check you need. A maintainer can mark the pull request `needs-lab-check`, run it on the candidate commit and post the outcome before merging. Include enough of the result for the author to reproduce a failure. Keep station addresses and credentials private. For sensitive findings, follow [SECURITY.md](SECURITY.md).

To help maintain a board or backend, say which one you can test and review in a [project issue](https://github.com/HI-REST/hfim/issues).

## Edit the docs

The manual in `docs/` is published as the documentation site. Check changes to the introductory project summary with the project maintainers. Use relative links between pages. Under `docs/`, put campaign instructions in `manual/`, simulator details in `backends/`, board-specific setup in `boards/` and command or file tables in `reference/`. Use [the glossary](docs/reference/glossary.md) for terms. Write plain US English in the present tense, without em dashes.

Before opening a pull request:

```sh
python3 docs/lint.py                         # links, writing conventions, shared content
python -m pip install -r docs/requirements.txt
mkdocs build --strict                        # the site builds with no warnings
```

For tables copied between pages, edit the source in `docs/shared/` and run `python3 docs/lint.py --fix`. The configuration reference is generated by `hfim config keys --markdown`; to check it against a specific HFIM installation, set `HFIM` to its executable.
