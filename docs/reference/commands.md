# Commands

Run `hfim <command> --help` for all options.

| Command | Does | Explained in |
|---|---|---|
| `hfim doctor` | reports what is installed and what is missing, each with the command that installs it | [README](../README.md#install) |
| `hfim doctor --board <board.yaml>` | checks only that board's `hardware:` section and what its station needs, from `hardware.host` | [Hardware backend](../backends/hardware.md#the-station) |
| `hfim doctor --on <server>` | checks the route to a Server: address, credential, API | [Running campaigns](../manual/running-campaigns.md#on-a-server) |
| `hfim doctor --json` | on a Server, prints the server section as JSON | |
| `hfim init [template] [dir]` | creates a campaign directory from a template and installs what it pins; on a terminal, without a template, lists the templates to pick from and asks for the directory; `--yes` asks nothing, `--no-install` only copies | [README](../README.md#install) |
| `hfim setup [--dry-run] [--from-source]` | checks the simulator, SDK and probe package the template pins, says what each is, and installs what is missing into `~/.hfim` with the full build output; `--from-source` builds a simulator image instead of downloading its prebuilt image | [Updating](../manual/updating.md#simulator-and-sdk) |
| `hfim update [version]` | reinstalls HFIM: the latest release, a release, or `main` | [Updating](../manual/updating.md) |
| `hfim template update` | brings template fixes into a campaign directory | [Updating](../manual/updating.md#the-template) |
| `hfim sim install [name[@version]]` | installs and registers a simulator release: `hfim sim install ovp` the newest one, `hfim sim install ovp@0.6.9` that one; `name` is the short name (`ovp`) or the full one (`hfim-sim-ovp`); without a name, the template's pin, or outside a campaign directory the list of known packages. A release whose manifest names a prebuilt image downloads it; any other release builds its image | [Updating](../manual/updating.md#simulator-and-sdk) |
| `hfim sim install <name> --from-source` | builds the Docker image on this machine even when the release names a prebuilt image | [Prebuilt images](../developers/extensions.md#prebuilt-images) |
| `hfim sim update <package> --rebuild` | installs an installed simulator release again: downloads its prebuilt image again, or builds it; with `--from-source`, builds it | |
| `hfim sim list` | lists the simulator packages this machine can see | |
| `hfim probe install [name[@version]]` | installs a probe package from its release tag, the newest one without a version; `name` is the short name (`openocd`) or the full one (`hfim-probe-openocd`); without a name, the template's `probe:` pin; `--path` installs a checkout | [Hardware backend](../backends/hardware.md#setup) |
| `hfim probe list` | lists the probe packages installed in `~/.hfim/probes` | [Hardware backend](../backends/hardware.md#setup) |
| `hfim sdk install [version or range]` | installs the highest hfim-sdk release in range; `--path` registers a checkout | [Updating](../manual/updating.md#simulator-and-sdk) |
| `hfim sdk update` | installs the highest hfim-sdk release inside the template's range | [Updating](../manual/updating.md#simulator-and-sdk) |
| `hfim uninstall [--yes]` | lists, then removes, what hfim installed on this computer | [Uninstalling](../manual/uninstalling.md) |
| `hfim build <benchmark dir>` | compiles a benchmark to an ELF, in a template with the compiler `hfim run` uses | [Writing a benchmark](../manual/writing-a-benchmark.md) |
| `hfim golden <benchmark> --config <file>` | runs the golden run | [Running campaigns](../manual/running-campaigns.md) |
| `hfim golden list`, `hfim golden prune` | lists, or removes, the golden runs kept on disk | |
| `hfim prepare <campaign.yaml>` | builds, runs the golden run and takes the checkpoint a campaign needs, and stops there | |
| `hfim run <campaign.yaml>` | runs a campaign; installs a missing pinned package, builds, and runs the golden run when needed; `--no-install` installs nothing | [Running campaigns](../manual/running-campaigns.md) |
| `hfim run --on <server> <campaign.yaml>` | runs a campaign on a server | [Running campaigns](../manual/running-campaigns.md#on-a-server) |
| `hfim remote add`, `list`, `remove`, `use`, `login`, `notify` | the Servers you run campaigns on | [Running campaigns](../manual/running-campaigns.md#on-a-server) |
| `hfim runs list`, `show`, `attach`, `cancel`, `fetch`, `clean` | the campaigns you sent to Servers | [Running campaigns](../manual/running-campaigns.md#on-a-server) |
| `hfim server` | installs, updates and checks a Server, on its host | [Server administration](../developers/server-administration.md) |
| `hfim results list` | lists campaigns and their outcomes | |
| `hfim results push`, `fetch`, `url` | stores a campaign's files in a results store, gets them back, or prints where they are | [Output files](output-files.md) |
| `hfim report [campaign_id]` | writes an HTML report | |
| `hfim sampling plan`, `combine` | the number of injections for an error margin; one total from campaigns of one zone each | [Statistical sampling](../manual/statistical-sampling.md) |
| `hfim config keys` | lists every campaign setting | [Configuration keys](configuration-keys.md) |

## Environment variables

| Variable | Default | Does |
|---|---|---|
| `HFIM_SERVER_PLAN` | `/etc/hfim/server.yaml` | the path of the Server Plan. When this file exists, the computer is a Server: `hfim doctor` checks the Server, `hfim uninstall` refuses, and the `hfim server` commands read and write the plan here. Unset, a new Server that uses the HFIM directory names keeps its plan in `/etc/hfim/server.yaml`. Leave it unset on a Server. The test suite sets it to a path in a temporary directory, so a test run on a Server never reads the Server's own plan. |
| `HFIM_INDEX_URL` | the `index.yaml` of `HI-REST/hfim-index` on GitHub | the package index that `hfim init`, `hfim sim install` and `hfim probe install` read to list templates and packages. When it cannot be read within a few seconds, the copy built into `hfim` is used. `off` uses only that copy. See [Package index](../developers/extensions.md#package-index). |
