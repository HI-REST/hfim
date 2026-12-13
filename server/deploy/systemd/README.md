# FIM per-student always-on fleet (systemd)

Each student gets a private, always-on distributed FIM backend: one gateway
(FastAPI over a per-user UNIX socket) and a fleet of N workers, all running as
that student's `fim-<user>` account and joined to a namespace only they share.
A campaign submitted with `hfim run --on <server>` fans out across their own
workers and writes results under their own home. No student can see, read, or
steal another student's jobs or results.

## What guarantees isolation

- **Process identity**: every unit runs as `User=fim-<student>`. Files written
  (results, ledger, work tree) are owned by that account, under their
  mode-700 home.
- **Queue namespace**: `FIM_QUEUE_NS=<student>` gives each student a private
  Redis consumer group (`fim-workers:<student>`) and streams
  (`campaign_jobs:<student>`, `results:<student>`). Redis is the only shared
  surface; the namespace partitions it. (In a shared group a foreign worker
  can steal jobs and hang a campaign.)
- **Redis ACL user**: each student's fleet authenticates as `fim-<student>`,
  a redis ACL user that can reach only those two streams and only with the
  commands hfim_server issues (`hfim_server/redis_acl.py`). Without it every
  student holds the shared password and can XDEL/XACK another student's
  jobs, add fake frames to their results stream, or read it.
- **Job signing**: the gateway signs every job with a per-student key and
  the worker refuses a job that does not verify, so even a job that reaches
  the stream cannot make a worker run code.
- **Resource slice**: both units run in `fim-<student>.slice`, which carries
  the CPU, memory and task limits `add-user.sh` sizes from `--workers`.
- **Socket**: the gateway listens on `/run/fim-<student>/api.sock`, in a 0700
  runtime dir owned by the student. Another uid cannot open it.

## Files

| File | Role |
|------|------|
| `fim-gateway@.service` | Per-student FastAPI gateway. Instance = username. |
| `fim-worker@.service`  | Per-student worker fleet (one unit, N forked workers via `python -m hfim_server.worker --pool N`). |
| `fim-fleet-enable.sh`  | Writes `/etc/hfim/<student>.env`, enables + starts both units. |
| `fim-fleet-disable.sh` | Stops + disables both units; `--purge` removes the env file. Never deletes student data. |
| `fim-redis-acl.sh`     | Creates/updates (or `--delete`s) the student's redis ACL user and `/etc/hfim/<student>.redis`. Called by `add-user.sh`. |

`/etc/hfim/<student>.env` is the single source of truth: the gateway and the
workers both read it, so the namespace,
Redis URL, ledger DB and socket path agree by construction. It holds no
secret (it names the redis password file, never the password), so it stays
0644.

## Install

`hfim server install --native <server/ of the hfim checkout>` does all of it:
the Server Release in `/opt/hfim/releases/`, the managed Redis container with
an aclfile and an admin password in `/etc/hfim/redis.pass` (0600 root), and,
for each account of the Server Plan (`/etc/hfim/server.yaml`), `add-user.sh`.
A change is an edit of the Server Plan and `hfim server install` again;
`hfim server update` installs a new release under Drain and rolls back on a
failed Health Check. `hfim doctor` reports the installation.

What the scripts do, each run by hfim as root:

```sh
sudo ./add-user.sh enrique --workers 2 --machine-env /etc/hfim/provision/account.env
sudo deploy/systemd/fim-redis-acl.sh enrique          # redis ACL user + /etc/hfim/enrique.redis
sudo deploy/systemd/fim-fleet-enable.sh enrique 2 --machine-env /etc/hfim/provision/account.env
```

`fim-fleet-enable.sh` writes `FIM_REDIS_USERNAME=fim-<student>` and
`FIM_REDIS_PASSWORD_FILE=/etc/hfim/<student>.redis`. An account without its
own Redis user is not started: there is no shared password. It
restarts a running fleet when the env file changed or the units are not yet
in `fim-<student>.slice`.

`add-user.sh` runs as root, but it never runs, reads, writes or chowns
anything inside the account's home itself: the Feeder Venv probe, the
workspace directories, `.ssh/authorized_keys` and `.fim_user.json` are
handled by the account (`runuser`), and a file there is replaced, never
written through a link. Run without `--workers`, it keeps the worker count
of `/etc/hfim/<student>.env`, never the one in the account's
`.fim_user.json`. An `authorized_keys` the account cannot read (an admin made
it root's) stops the update with the `chown` to run, because replacing it
would drop the lines it holds.

`fim-redis-acl.sh` talks to redis with the admin password through a host
`redis-cli` if there is one, else `docker exec` into `FIM_REDIS_CONTAINER`
(default `fim-redis`). It builds the rules with `/opt/hfim/.venv/bin/python3
-m hfim_server.redis_acl`, so the Active Release must hold this version.

## Resource limits

`add-user.sh` writes `/etc/systemd/system/fim-<student>.slice` with
`CPUQuota` (one core per worker), `MemoryMax` (1 GB per worker plus 512 MB
for the gateway) and `TasksMax` (threads: 256 + workers * (128 + 2 * nproc),
see the comment in add-user.sh). Both fleet units run in it through
`Slice=fim-%i.slice`. Any limits on `user-<uid>.slice` stay, but they
only cover the student's ssh sessions. Check with
`systemctl status fim-<student>.slice` (tasks and memory in use) and
`systemctl show -p ControlGroup fim-worker@<student>`.

## Per-campaign snapshots

Every submit freezes the campaign's ELF, benchmark dir and golden dir under
`$FIM_WORK_ROOT/campaigns/<cid>/inputs`. The worker that stamps a queued
campaign's terminal status, or the gateway when an inline campaign's runner
exits, removes `inputs/`. The gateway also sweeps, at startup and every six
hours, whole `campaigns/<cid>` dirs older than `FIM_SNAPSHOT_RETENTION_DAYS`
(default 7, 0 turns it off) whose ledger status is done, failed or cancelled.

## Verify

```sh
systemctl status fim-gateway@enrique fim-worker@enrique
journalctl -u fim-worker@enrique -f
```

## Rollback

```sh
sudo deploy/systemd/fim-fleet-disable.sh enrique          # stop, keep env
sudo deploy/systemd/fim-fleet-disable.sh enrique --purge  # also remove env
```

With the fleet down, the Gateway refuses new Submissions (`no_live_worker`);
a Submission never falls back to an inline run.
