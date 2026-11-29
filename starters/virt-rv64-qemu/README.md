# Generic RV64 on QEMU virt

This starter targets one generic RV64 hart and 128 MiB of RAM. Fibonacci
exercises an integer calculation without a host process. The motor example
closes a feedback loop between bare-metal C firmware and a headless Python
model over UART0. The starter manifest records its version, compatible core
range, SDK release and upstream QEMU package.

## Export and build

From the root of an HFIM checkout containing this starter,
export its committed files into a **new** directory. Choose a path without
spaces for the SDK build.

```sh
mkdir ../virt-rv64-lab &&
  git archive HEAD:starters/virt-rv64-qemu | tar -x -C ../virt-rv64-lab
cd ../virt-rv64-lab
```

The exported directory is the campaign project. To pick up a later starter
version, export that revision into a fresh directory and review the diff.
The standalone export has no template-update remote.

With HFIM 1.15.5, hfim-sdk 1.4.0 and a native RV64 cross-compiler
such as `riscv64-unknown-elf-gcc` on PATH, build from the project root.
If the SDK is missing, `hfim sdk install` reads the manifest pin.

```sh
hfim build --local benchmarks/fibonacci
hfim build --local benchmarks/motor_controller
```

The SDK writes each ELF into its benchmark's `build/` directory. The
expected Fibonacci observable is `sequence[0..31]`, beginning at 0, 1
and ending at 1346269. The motor observables are `completed_ticks` and
the 32 entries of `drive_history`.

Inspect the campaign configurations and preparation plans without running
injections. Both configurations take `virt` and `rv64` from `board.yaml`
and `hfim-sim-qemu@9.2.4` from `hfim.yaml`.

```sh
hfim run --local --explain campaigns/fibonacci.yaml
hfim run --local --explain campaigns/motor_controller.yaml
```

## Motor and UART protocol

Each successful request and reply advances the model by one logical tick.
The motor starts at speed 0. For ticks 0–15 the controller requests speed
60, then it requests 30 through tick 31. It integrates half the speed
error into its previous drive and clamps the drive to 0–100. The campaign
targets the SDK's `fim_breakpoint` inside that calculation so time spent
waiting for a UART byte does not select an injection point.

All fields below occupy one byte. Letters are literal ASCII bytes. Tick,
speed and drive are unsigned binary values. The feeder opens the POSIX
PTY in raw mode and initiates the exchange.

| Host sends | Controller replies | Meaning |
|---|---|---|
| `H` | `R` | Start a fresh run at tick 0. |
| `S tick speed` | `D tick drive` | Advance once using the matching tick and drive. Speed and drive range from 0 to 100. |
| `E` | `F` | Finish after exactly 32 exchanges. |
| `A` | | Release the controller to call `fim_exit(0)`. |
| `0xff` | | Abort. The controller takes its failure exit. |

Replace `advance(speed, drive)` in `benchmarks/motor_controller/motor.py` to
supply another plant. It returns the next integer speed in 0–100. The
included model moves a quarter of the way from measured speed to applied
drive each tick, rounding to the nearest integer. A completed exchange
flushes one CSV row with `tick,speed,drive,next_speed`. The first row with
the included plant is `0,0,30,8`.

HFIM expands the feeder command in `campaigns/motor_controller.yaml`.
Its `{injection_outdir}/motor.csv` goes beside the individual injection's
output or into the Golden directory during a Golden run. A failed run
can leave a partial CSV. By default the feeder waits up to 60 wall-clock
seconds per reply. A timeout, protocol error, Ctrl-C or SIGTERM makes it
attempt to send STOP and close the port. The firmware also bounds UART
waits using the board timer.

## Verification and execution scope

From the **core checkout**, run the offline protocol and configuration
tests with a host C compiler, Python and the core test dependencies.

```sh
python -m pytest -q tests/starters/test_virt_rv64.py
```

The tests compile the controller source for the host, substitute byte I/O
for the UART and exercise the configured feeder through a real PTY. The
RV64 build includes the board's MMIO driver and the SDK instrumentation.

## Run on a server

From the exported project, use the name of a configured HFIM server in
place of `lab`. To run just the fault-free motor and measure its outputs,
submit a Golden. To inject faults, submit the corresponding campaign.

```sh
hfim golden --on lab motor_controller --config campaigns/motor_controller.yaml
hfim run --on lab campaigns/fibonacci.yaml
hfim run --on lab campaigns/motor_controller.yaml
```

With the pinned native QEMU package, the Fibonacci Golden produced the
expected 32 numbers. The motor Golden exchanged all 32 UART messages and
its trace matched all 32 values in the firmware's `drive_history`.
The Golden trace stays in the server workspace. Each injected run starts
its own feeder. The client fetched all eight motor traces under
`results/<campaign-id>/injections/<index>/motor.csv`. Seven reached 32
ticks. One fault interrupted the exchange after 26.

Keep the relative `elf_path` in the motor campaign when adapting it. The
worker needs the path to discover registers and to find the feeder beside
the benchmark. It refers to the ELF the SDK builds in the project.

The motor selects native QEMU so that the feeder can open the UART's PTY.
In the packaged Docker image, the same `/dev/pts/N` pathname on the host
and in the container can identify two different terminals. The HFIM
server also rejects campaigns that request the Docker simulator runtime.
