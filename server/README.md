# hfim-server

Runs HFIM campaigns as a shared service: an API gateway, a redis job
queue, and a fleet of workers that each run one injection. Use it when
campaigns are long enough to want a queue and several cores; a single
machine does not need it.

Full documentation is in [docs/](../docs/README.md). This README covers
only running the server itself.

## Run it

On the server, install hfim first (`pipx install hfim-cli`). Then
`hfim server install --native` (or `--docker`) installs a Server from
this directory, and `hfim server update` updates it. The requirements and
every step are in
[Server administration: Install](../docs/developers/server-administration.md#install).

The gateway and workers run as systemd units per account (or compose
projects in the docker form), with Redis in the Docker container
`fim-redis` in both forms. `deploy/systemd/`, `docker-compose.yml` and
`manifest.yaml` hold what `hfim server` runs; none of them is started by hand.

A Member runs campaigns from a laptop with `hfim run --on <server>` (Server API v1, `hfim_server/v1`).
The gateway, the workers, `add-user.sh` and the fleet scripts serve `hfim run --on`.

## What is here

| Package | What it does |
|---|---|
| `hfim_server/api` | the gateway: authentication, the SQLite ledger, the campaign expander |
| `hfim_server/worker` | pulls a job off the redis stream and runs one injection |
| `hfim_server/tcp` | the newline-JSON server the client talks to |

It depends on [HFIM](../README.md), which
does the injection. Core does not depend on this.

## Contributing

Run the tests with `pytest` from this directory. Changes that affect
core's schema (injections.csv, the outcome vocabulary) belong in core.
