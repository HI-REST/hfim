# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
GEM5Controller: subprocess-based gem5 driver for FIM fault injection.

Launches gem5 as subprocesses (one per golden run or injection) and parses
output files (stats.txt, simout, injection report JSON). Supports two
execution modes transparently:

1. Native Linux: gem5 binary at configured path → subprocess.run([binary, ...])
2. macOS Docker fallback: gem5 binary not found → docker run with volume mounts

Detection logic:
- if os.path.isfile(self.gem5_binary) → native subprocess
- elif shutil.which('docker') → docker run with volume mounts
- else → raise RuntimeError

The caller (GEM5SimulatorController) shouldn't know or care which mode is used.
"""

import functools
import inspect
import logging
import os
import re
import shutil
import subprocess
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, NamedTuple

from fim.analysis.observable_state import load_state_json
from fim.core import stderr_spill
from fim.core.simulator_controller import GoldenResult, InjectionRun
from fim.core.injection_integrity import report_rejection, with_rejection

logger = logging.getLogger(__name__)

# --- Constants ---

# Environment variable to override the gem5 binary path
ENV_GEM5_BINARY = "FIM_GEM5_BINARY"
# Image to run gem5 inside (bind-mount the binary, libpython matches)
ENV_GEM5_IMAGE = "FIM_GEM5_IMAGE"
# LD_LIBRARY_PATH the container needs (DRAMsim3, NVMain shared libs)
ENV_GEM5_LD_PATH = "FIM_GEM5_LD_PATH"

# Default paths
DEFAULT_GEM5_BINARY = "build/RISCV/gem5.opt"
DEFAULT_CPU_MODEL = "AtomicSimpleCPU"
DEFAULT_MEMORY_SIZE = "256MB"
DEFAULT_TIMEOUT_SECONDS = 300
DEFAULT_WARMUP_INSTRUCTIONS = 1000
DEFAULT_MAX_TICKS = 0  # 0 means no limit

# Docker image name for the gem5 fallback (FIM_GEM5_IMAGE overrides)
DOCKER_IMAGE = "fim-gem5"

# Execution modes
MODE_NATIVE = "native"           # gem5.opt invoked directly on host
MODE_DOCKER = "docker"           # fim-gem5 image with gem5.opt on PATH
MODE_DOCKER_IMAGE = "docker_image"  # simulator package image: binary + configs inside
MODE_DOCKER_HOSTBIN = "docker_hostbin"  # bind-mount host gem5 dir into FIM_GEM5_IMAGE

# gem5 exit cause patterns
EXIT_CAUSE_NORMAL = "normal_exit"
EXIT_CAUSE_TIMEOUT = "timeout"
EXIT_CAUSE_MAX_INSTS = "max_insts"
EXIT_CAUSE_UNKNOWN = "unknown"
# A full-system single-run image stopped at the first commit of fim_exit
# (hfim-sim-gem5 >= 23.5.0, --stop-at-fim-exit); a0 there, in the state
# dump's fim_exit_a0, is the image's exit code.
EXIT_CAUSE_FIM_EXIT = "fim_exit"
# The gem5_args flag of a single-run campaign.
SINGLE_RUN_FLAG = "--stop-at-fim-exit"
# The run hit a simulation limit before it ended: the instruction budget
# (--max-insts, hang_icount_factor; a full-system script also reports a
# run that stopped committing this way) or --max-ticks. It never reached
# its end, so it is a hang, never an output to compare.
EXIT_CAUSE_MAX_TICKS = "max_ticks"
# A single-run image stopped at the script's UART line limit before
# fim_exit (hfim-sim-gem5 d1_board.single_run_cause): it never reached its
# end, so it is a hang as well. A run that is not single-run stops there as
# "uart_lines", its normal end.
EXIT_CAUSE_MAX_UART_LINES = "max_uart_lines"
HANG_EXIT_CAUSES = (EXIT_CAUSE_MAX_INSTS, EXIT_CAUSE_MAX_TICKS, EXIT_CAUSE_MAX_UART_LINES)
# A state dump count the FIMController never set (its probe did not fire).
ICOUNT_UNSET = (1 << 64) - 1
# How gem5 itself names the instruction limit as an exit cause.
GEM5_MAX_INSTS_TEXT = "a thread reached the max instruction count"
# gem5's C++ logger exits 1 on fatal and aborts on panic. libc assertions
# name the executable and source location before the failed expression.
# Only process statuses consistent with these stderr diagnostics match.
GEM5_SOURCE = r"(?:[^:\s]*/)?(?:src|build)/[^:\s]+:[0-9]+:"
GEM5_FATAL = re.compile(rf"^{GEM5_SOURCE} fatal: [^\r\n]+", re.MULTILINE)
GEM5_ABORT = re.compile(
    rf"^(?:{GEM5_SOURCE} panic: [^\r\n]+|"
    rf"(?:[^:\s]*/)?gem5[\w.-]*: {GEM5_SOURCE} "
    r"(?=[^\r\n]*Assertion )[^\r\n]+ failed\.\r?$)",
    re.MULTILINE,
)
# gem5's SIGABRT handler also identifies the abort independently of the
# executable name printed by libc. An early abort may have no tick yet.
GEM5_ABORT_BACKTRACE = re.compile(
    r"^(Program aborted(?: at tick [0-9]+)?)\r?\n"
    r"(?:\r?\n)*--- BEGIN LIBC BACKTRACE ---\r?$",
    re.MULTILINE,
)
# SIGABRT is negative for a native subprocess and encoded as 128 + 6
# by Docker and shell wrappers.
GEM5_ABORT_STATUSES = (-6, 134)

# Reserved by gem5's opt-in full-system model-stop exit event.
MODEL_STOP_STATUS = 86
MODEL_STOP_MARKER = "FIM_SIMULATOR_STOP_V1"
MODEL_STOP_RECORD = re.compile(rf"^{MODEL_STOP_MARKER}\b[^\r\n]*(?:\r?\n|$)", re.MULTILINE)
MODEL_STOP_REASONS = (
    "unmodeled_data_response",
    "unmodeled_store_response",
    "unmodeled_cache_response",
)


# These two messages were previously treated as a hang without confirming
# the process status. If the run also has no independent end record, they
# leave the guest outcome unknown.
ACCESS_ERROR_DIAGNOSTICS = (
    "Received error response packet",
    "Assertion `!is_error' failed",
)

# A cache read the ECC cannot correct gets an error response, and most gem5
# models stop on one. _ecc_detection_stop tells that stop from any other by
# the order of the log: the verdict line, then, as the first failure gem5
# reports, one it raises only for an error response.
CACHE_ECC_DETECTION_LINE = re.compile(
    r"FIM-ECC (?:detected|false_due|parity_detected|parity_check_false_due) ")
GEM5_FAILURE_LINE = re.compile(
    rf"\b(?:panic|fatal): |\bAssertion `|^{MODEL_STOP_MARKER}\b|^Program aborted\b")
ERROR_RESPONSE_STOP = re.compile(
    r"setBadAddress\(\): Assertion `isResponse\(\)' failed"
    r"|Assertion `!is_error' failed"
    r"|(?:Instruction fetch|Data (?:access|fetch|write)|Atomic access) \(.*\) failed: "
    r"|fatal: Received error response packet"
    rf"|^{MODEL_STOP_MARKER} unmodeled_(?:data|store|cache)_response$")

# The exact committed-instruction count the config script prints at the end
# of a run, next to FIM_EXIT_CAUSE (_instruction_cutoff).
FIM_TOTAL_INSTRUCTIONS_PREFIX = "FIM_TOTAL_INSTRUCTIONS:"
# The config script's exit record as a structured line: the marker begins
# the line (_exit_records). Every reader of the record (the exit cause, the
# access-fault check and _instruction_cutoff) reads only such lines, so a
# wrapper or log line that quotes an earlier record inside its own text is
# no record.
FIM_EXIT_CAUSE_PREFIX = "FIM_EXIT_CAUSE:"
# The causes of an exit record that name the instruction budget: the
# current package's label and gem5's own wording, which a package older
# than 23.5.0 prints as the cause.
INSTRUCTION_BUDGET_CAUSES = (EXIT_CAUSE_MAX_INSTS, GEM5_MAX_INSTS_TEXT)

# Pattern for gem5's standard exit line
GEM5_EXIT_PATTERN = re.compile(r"Exiting @ tick \d+ because (.+)")

# stats.txt key patterns
STATS_PATTERN = re.compile(r"^([\w.]+)\s+([^\s#]+)")

# The cache geometry and its CLI arguments: the `cache_config` Setting is
# read by the gem5 View (fim.core.gem5_launch).
from fim.core.gem5_launch import (DEFAULT_CACHE_CONFIG, cache_args,  # noqa: E402,F401
                                  default_cache_geometry)
from fim.core.machine_binding import gem5_machine  # noqa: E402



class GuestOutput(NamedTuple):
    """The guest's output of a run (GEM5Controller.guest_output).

    text: the streams decoded and joined, for display, and for the guest's
    markers (detection_string, crash_patterns) only when there are no
    streams (the classifier searches each stream on its own); "" when the
    run has no guest stream, so host text never stands in for the guest's.
    comparable: True for the guest's own stream,
    False when the run has none where the package writes one, None for an
    SE package that writes the program into gem5's console. streams: the
    bytes of each guest stream as written (simout; or stdout, stderr), the
    ones the output comparison reads; None for the console."""
    text: str
    comparable: Optional[bool]
    streams: Optional[Tuple[bytes, ...]] = None


def _failure_excerpt(stderr: str) -> str:
    """The 500 characters of gem5's stderr that say why it stopped: from
    the first cache ECC detection or failure line on, past the start-up
    warnings that fill the head of every log; the head when there is none."""
    start = 0
    for line in stderr.splitlines(keepends=True):
        if CACHE_ECC_DETECTION_LINE.search(line) or GEM5_FAILURE_LINE.search(line):
            return stderr[start:start + 500]
        start += len(line)
    return stderr[:500]


def _decode(data: bytes) -> str:
    # Display and marker search only; the comparison reads the bytes.
    return data.decode("utf-8", errors="replace")


def _simulator_abort(console: str) -> bool:
    """Whether gem5's console shows a simulator abort (classifier's
    signatures): read there, whatever stream is the guest's output."""
    from fim.analysis.classifier import looks_like_simulator_abort
    return looks_like_simulator_abort(console)


def _model_stop_error(returncode: int, stderr: str) -> Optional[str]:
    """Recognize the simulator's reserved process status and stderr record."""
    if _model_stop_is_valid(returncode, stderr):
        record = MODEL_STOP_RECORD.search(stderr).group().rstrip("\r\n")
        return f"infrastructure failure: gem5 model unavailable (exit {returncode}): {record}"
    if returncode == MODEL_STOP_STATUS:
        return ("infrastructure failure: gem5 model stop record missing or invalid "
                f"(exit {returncode})")
    if MODEL_STOP_RECORD.search(stderr):
        return f"infrastructure failure: gem5 model stop record with unexpected exit {returncode}"
    return None


def _model_stop_is_valid(returncode: int, stderr: str) -> bool:
    """One complete model stop record, with the status reserved for it."""
    if returncode != MODEL_STOP_STATUS:
        return False
    records = MODEL_STOP_RECORD.finditer(stderr)
    first = next(records, None)
    return (first is not None and first.group().endswith("\n")
            and next(records, None) is None
            and first.group().rstrip("\r\n")
            in {f"{MODEL_STOP_MARKER} {reason}" for reason in MODEL_STOP_REASONS})


def _ecc_detection_stop(stderr: str) -> Optional[str]:
    """The line on which gem5 stopped because the cache ECC answered a read
    with an error, or None.

    Up to that read the run is the golden one (the fault sits unread beside
    the line), so nothing else can have produced an error response: the
    first failure after the verdict is its consequence exactly when it is
    one of ERROR_RESPONSE_STOP. Another failure, one before the verdict, or
    a run without a verdict is the simulator's own."""
    detected = False
    for line in (raw.rstrip("\r") for raw in stderr.split("\n")):
        if GEM5_FAILURE_LINE.search(line):
            return (line.strip()[:500]
                    if detected and ERROR_RESPONSE_STOP.search(line) else None)
        detected = detected or bool(CACHE_ECC_DETECTION_LINE.search(line))
    return None


def _simulator_failure(returncode: Optional[int], stderr: str) -> Optional[str]:
    """The host diagnostic, corroborated by the status gem5 exits with."""
    if returncode == 1:
        match = GEM5_FATAL.search(stderr)
    elif returncode in GEM5_ABORT_STATUSES:
        match = GEM5_ABORT.search(stderr)
        if not match:
            backtrace = GEM5_ABORT_BACKTRACE.search(stderr)
            return backtrace.group(1) if backtrace else None
    else:
        return None
    return match.group(0)[:500] if match else None


def _exit_records(stdout: Optional[str]) -> Tuple[List[str], List[str]]:
    """(causes, totals): the FIM_EXIT_CAUSE and FIM_TOTAL_INSTRUCTIONS
    records of the simulator's stdout, in order, each the text after its
    marker with a trailing CR removed.

    A record is a line that begins with its marker. Only a newline ends a
    line (print writes one), so a form feed or Unicode separator inside a
    wrapper's line starts no record, and a marker quoted inside another
    line is ignored."""
    causes, totals = [], []
    for line in (stdout or "").split("\n"):
        if line.endswith("\r"):
            line = line[:-1]
        if line.startswith(FIM_EXIT_CAUSE_PREFIX):
            causes.append(line[len(FIM_EXIT_CAUSE_PREFIX):])
        elif line.startswith(FIM_TOTAL_INSTRUCTIONS_PREFIX):
            totals.append(line[len(FIM_TOTAL_INSTRUCTIONS_PREFIX):])
    return causes, totals


def _read_state_dump(path: str) -> Dict:
    """Decode the one state record used for both its output and its end."""
    with open(path) as stream:
        dump = load_state_json(stream)
    for field in ("fim_init_icount", "fim_exit_icount"):
        count = dump.get(field, ICOUNT_UNSET)
        if type(count) is not int or not 0 <= count <= ICOUNT_UNSET:
            raise ValueError(f"Invalid {field}")
    start = dump.get("fim_init_icount", ICOUNT_UNSET)
    stop = dump.get("fim_exit_icount", ICOUNT_UNSET)
    if start != ICOUNT_UNSET and stop < start:
        raise ValueError("Inverted gem5 instruction window")
    return dump


def _exit_a0(dump: Dict) -> Optional[int]:
    """The signed 64-bit register recorded at fim_exit, if it was reached."""
    if dump.get("fim_exit_icount") == ICOUNT_UNSET:
        return None
    value = dump.get("fim_exit_a0")
    return value if type(value) is int and -(1 << 63) <= value < (1 << 63) else None

def _owns_directory(parameter):
    """Run one attempt as the only owner of the output directory its
    `parameter` argument names, from before the earlier attempt's records
    are removed until its own are read. An attempt that starts while
    another still runs there (a job taken over too early) changes nothing
    and is an infrastructure failure."""
    def wrap(attempt):
        signature = inspect.signature(attempt)

        @functools.wraps(attempt)
        def owned(self, *args, **kwargs):
            directory = signature.bind(self, *args, **kwargs).arguments[parameter]
            os.makedirs(directory, exist_ok=True)
            with ExitStack() as owner:
                try:
                    owner.enter_context(stderr_spill.directory_lock(directory))
                except stderr_spill.LockUnsupported as exc:
                    # No directory locks on this filesystem: one attempt at
                    # a time is then the campaign's own guarantee, as before.
                    logger.warning("Output directory %s cannot be locked: %s", directory, exc)
                except OSError as exc:
                    # Held by another attempt, or not known to be free (no
                    # descriptor left, no permission): nothing is removed.
                    reason = (exc if isinstance(exc, stderr_spill.CaptureError)
                              else f"the output directory could not be owned: {exc}")
                    return InjectionRun(
                        output="",
                        exit_code=None,
                        timed_out=False,
                        crashed=False,
                        execution_time=0.0,
                        completed=False,
                        error_message=f"infrastructure failure: {reason}; no gem5 was launched",
                    )
                return attempt(self, *args, **kwargs)

        return owned

    return wrap


@dataclass
class FaultSpec:
    """Specification for a single fault injection in gem5."""

    target_type: str  # register, cache, memory
    target_name: str  # register ABI name (a0, sp) or cache level (l1d, l1i, l2)
    fault_model: str  # bit_flip, stuck_at_0, stuck_at_1
    fault_mask: int  # bit mask (0 = random single bit)
    instruction_count: int  # instruction count at which to inject
    warmup_instructions: int = DEFAULT_WARMUP_INSTRUCTIONS
    # Cache slot. None = let C++ pick a random slot. Set to a
    # non-negative int to target a specific cache slot. Range validation lives in CacheCampaign.
    cache_set: Optional[int] = None
    cache_way: Optional[int] = None
    # The byte of the line, drawn from the campaign seed. None = gem5 draws.
    cache_byte: Optional[int] = None
    # Seed of the DRAM injector's own draws (address, bits), derived from
    # the campaign seed and the injection id. None = gem5 seeds from the
    # injection instant.
    dram_seed: Optional[int] = None
    # cache_lines: valid - the number gem5 takes modulo the valid lines
    cache_valid_pick: Optional[int] = None
    # A memory fault: the bytes gem5 reads and writes at the address
    # (memory_access_size), the width fault_mask lies in. None for others.
    fault_size: Optional[int] = None


class GEM5Controller:
    """Subprocess-based gem5 driver.

    Launches gem5 as isolated subprocesses - one per golden run or injection.
    Parses gem5 output files (stats.txt, simout, injection report JSON).
    Transparently uses native execution or Docker fallback.
    """

    def __init__(
        self,
        gem5_binary: Optional[str] = None,
        golden_config: Optional[str] = None,
        inject_config: Optional[str] = None,
        cpu_model: str = DEFAULT_CPU_MODEL,
        # The CPU clock the board or the campaign states; None
        # leaves the config script's own (1GHz) and passes nothing.
        cpu_clock: Optional[str] = None,
        cache_config: Optional[Dict] = None,
        memory_size: str = DEFAULT_MEMORY_SIZE,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        max_ticks: int = DEFAULT_MAX_TICKS,
        # Memory-backend selection plumbed to the gem5 Python config
        mem_backend: str = "gem5_builtin",
        dramsim3_ini: Optional[str] = None,
        nvmain_config: Optional[str] = None,
        # CPU count forwarded to fim_inject_ruby.py (--num-cpus).
        # 1 is a single-core run.
        num_cpus: int = 1,
        # Simulator package image with the binary and
        # config scripts INSIDE it (hfim-sim-gem5). When set, gem5_binary and
        # the config scripts are in-image paths and only the run's own host
        # dirs are mounted.
        docker_image: Optional[str] = None,
        docker_env: Optional[Dict[str, str]] = None,
        # The campaign's gem5_args, appended to every golden and injection
        # command after the derived arguments.
        extra_args: Optional[List[str]] = None,
        # The platform the image runs on (gem5_platform, resolved by
        # gem5_launch): "" for SE, else a full-system board.
        gem5_platform: str = "",
        # The package's guest_output (manifest): the option its SE scripts
        # take to write the program's own stdout and stderr to these files
        # in the outdir. Empty when it declares none.
        guest_output_option: str = "",
        guest_output_files: Optional[List[str]] = None,
    ):
        """Initialize GEM5Controller.

        Args:
            gem5_binary: Path to gem5 binary. Falls back to FIM_GEM5_BINARY
                         env var, then DEFAULT_GEM5_BINARY.
            golden_config: Path to fim_golden.py config script.
            inject_config: Path to fim_inject.py config script.
            cpu_model: CPU model for injection runs (TimingSimpleCPU, MinorCPU, etc.).
            cpu_clock: CPU clock (e.g. "1GHz"); None passes no --cpu-clock.
            cache_config: Cache hierarchy configuration dict.
            memory_size: Memory size string (e.g. "256MB").
            timeout_seconds: Subprocess timeout in seconds.
            max_ticks: Maximum simulation ticks (0 = unlimited).
        """
        # A campaign hands the bound binary (fim.core.machine_binding); a
        # controller built without one takes the machine's own the same way.
        if not gem5_binary:
            from fim.core.machine_binding import gem5_binding
            gem5_binary = gem5_binding({}).binary
        self.gem5_binary = gem5_binary
        self.golden_config = golden_config
        self.inject_config = inject_config
        self.cpu_model = cpu_model
        self.cpu_clock = cpu_clock
        self.cache_config = cache_config if cache_config is not None else default_cache_geometry()
        self.memory_size = memory_size
        self.timeout_seconds = timeout_seconds
        self.max_ticks = max_ticks
        self.mem_backend = mem_backend
        self.dramsim3_ini = dramsim3_ini
        self.num_cpus = int(num_cpus or 1)
        self._package_image = docker_image
        self._package_env = dict(docker_env or {})
        self.extra_args = list(extra_args or [])
        self.gem5_platform = "" if gem5_platform == "se" else (gem5_platform or "")
        self.guest_output_option = guest_output_option or ""
        self.guest_output_files = list(guest_output_files or [])
        # SE runs ask the package for the program's own files, and read
        # them, only when it declares both the option and the files.
        self.reads_guest_files = bool(
            not self.gem5_platform and self.guest_output_option and self.guest_output_files)
        # A single-run image (init, fim_init, test, fim_exit(code)) runs
        # to the first commit of fim_exit; its exit code is a0 there.
        self.single_run = SINGLE_RUN_FLAG in self.extra_args
        self.nvmain_config = nvmain_config
        self._docker_image = ""  # set by _detect_execution_mode if MODE_DOCKER_HOSTBIN

        self._mode = self._detect_execution_mode()
        logger.info(
            "GEM5Controller initialized: mode=%s, binary=%s, cpu=%s",
            self._mode, self.gem5_binary, self.cpu_model,
        )

    @property
    def execution_mode(self) -> str:
        """Return current execution mode ('native' or 'docker')."""
        return self._mode

    def _detect_execution_mode(self) -> str:
        """Detect whether to use native, docker_hostbin, or plain docker mode.

        Priority:
          1. If FIM_GEM5_IMAGE is set AND gem5 binary exists → docker_hostbin
             (bind-mount host binary into a container with matching libpython).
             This is the canonical path for our deployment: gem5 was built
             inside ghcr.io/gem5/ubuntu-22.04_all-dependencies:v23-0 which has
             libpython3.10; the host runs python3.11.
          2. Else if binary exists → native (assume host libs match).
          3. Else if docker available → docker fallback (fim-gem5 image).
          4. Else RuntimeError.
        """
        if self._package_image:
            logger.info("Using simulator package image %s (binary %s inside)",
                        self._package_image, self.gem5_binary)
            self._docker_image = self._package_image
            return MODE_DOCKER_IMAGE
        image = gem5_machine().image
        if image and os.path.isfile(self.gem5_binary):
            logger.info(
                "Using docker_hostbin mode: binary=%s image=%s",
                self.gem5_binary, image,
            )
            self._docker_image = image
            return MODE_DOCKER_HOSTBIN

        if os.path.isfile(self.gem5_binary):
            logger.debug("Native gem5 binary found at %s", self.gem5_binary)
            return MODE_NATIVE

        if shutil.which("docker"):
            logger.info(
                "gem5 binary not found at %s, using Docker fallback",
                self.gem5_binary,
            )
            return MODE_DOCKER

        raise RuntimeError(
            f"gem5 not available: binary not found at '{self.gem5_binary}' "
            f"and Docker is not installed. Install gem5 natively or via Docker."
        )

    def _build_native_cmd(
        self, config_script: str, outdir: str, extra_args: List[str]
    ) -> List[str]:
        """Build command list for native gem5 execution."""
        cmd = [self.gem5_binary, f"--outdir={outdir}", config_script]
        cmd.extend(extra_args)
        return cmd

    def _build_docker_hostbin_cmd(
        self, config_script: str, outdir: str, extra_args: List[str],
        volume_mounts: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Bind-mount host gem5 dir into FIM_GEM5_IMAGE and invoke the binary.

        Used when the gem5 binary was built inside a specific container image
        (e.g. ghcr.io/gem5/ubuntu-22.04_all-dependencies:v23-0) with a libpython
        version that doesn't match the host. We bind the absolute binary path
        in unchanged so it can dlopen its build-time libs.
        """
        abs_outdir = os.path.abspath(outdir)
        abs_config = os.path.abspath(config_script)
        config_dir = os.path.dirname(abs_config)
        gem5_root = os.path.dirname(os.path.dirname(os.path.dirname(self.gem5_binary)))
        # gem5_root = .../nv-gem5; build/RISCV/gem5.opt is 3 dirs below
        machine = gem5_machine()
        ld_path = machine.ld_path

        cmd = [
            "docker", "run", "--rm",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-e", "PYTHONIOENCODING=utf-8",
            "-e", "LC_ALL=C.UTF-8",
            "-e", "LANG=C.UTF-8",
            # fim_inject_ruby resolves gem5's stock configs/
            # via FIM_GEM5_CONFIGS; pass it through when the export sets it.
            *(
                ["-e", f"FIM_GEM5_CONFIGS={fim_gem5_configs}"]
                if (fim_gem5_configs := machine.configs)
                else []
            ),
            "-v", f"{gem5_root}:{gem5_root}",
            "-v", f"{abs_outdir}:{abs_outdir}",
            "-v", f"{config_dir}:{config_dir}:ro",
        ]
        if ld_path:
            cmd.extend(["-e", f"LD_LIBRARY_PATH={ld_path}"])
        if volume_mounts:
            for host_path, container_path in volume_mounts.items():
                # Skip empty paths - gem5 campaigns without checkpoints pass
                # checkpoint_dir="" which would produce a malformed -v spec.
                if not host_path or not container_path:
                    continue
                abs_host = os.path.abspath(host_path)
                cmd.extend(["-v", f"{abs_host}:{container_path}"])
        cmd.extend([
            self._docker_image,
            self.gem5_binary,
            f"--outdir={abs_outdir}",
            abs_config,
        ])
        cmd.extend(extra_args)
        return cmd

    def _build_docker_image_cmd(
        self, config_script: str, outdir: str, extra_args: List[str],
        volume_mounts: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Run the binary that lives INSIDE a simulator package image.

        Only the run's host directories are mounted (output dir, ELF dir,
        any extra mounts such as a DRAMsim3 ini dir); the binary, the
        config scripts and the simulator libraries come from the image,
        so what runs is exactly what the manifest version says.
        """
        abs_outdir = os.path.abspath(outdir)
        cmd = [
            "docker", "run", "--rm",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-e", "PYTHONIOENCODING=utf-8",
            "-e", "LC_ALL=C.UTF-8",
            "-e", "LANG=C.UTF-8",
            "-v", f"{abs_outdir}:{abs_outdir}",
        ]
        for k, v in self._package_env.items():
            cmd.extend(["-e", f"{k}={v}"])
        if volume_mounts:
            for host_path, container_path in volume_mounts.items():
                if not host_path or not container_path:
                    continue
                cmd.extend(["-v", f"{os.path.abspath(host_path)}:{container_path}"])
        cmd.extend([
            self._package_image,
            self.gem5_binary,
            f"--outdir={abs_outdir}",
            config_script,
        ])
        cmd.extend(extra_args)
        return cmd

    def _build_docker_cmd(
        self, config_script: str, outdir: str, extra_args: List[str],
        volume_mounts: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        """Build command list for Docker-based gem5 execution.

        Mounts the output directory and any additional paths as volumes
        so gem5 output appears on the host filesystem.
        """
        # Resolve paths to absolute for Docker volume mounts
        abs_outdir = os.path.abspath(outdir)
        abs_config = os.path.abspath(config_script)
        config_dir = os.path.dirname(abs_config)

        cmd = [
            "docker", "run", "--rm",
            "-v", f"{abs_outdir}:{abs_outdir}",
            "-v", f"{config_dir}:{config_dir}:ro",
        ]

        # Mount additional volumes (benchmarks, golden checkpoints, etc.)
        if volume_mounts:
            for host_path, container_path in volume_mounts.items():
                if not host_path or not container_path:
                    continue
                abs_host = os.path.abspath(host_path)
                cmd.extend(["-v", f"{abs_host}:{container_path}"])

        cmd.extend([
            DOCKER_IMAGE,
            "gem5.opt",
            f"--outdir={abs_outdir}",
            abs_config,
        ])
        cmd.extend(extra_args)
        return cmd

    def _run_subprocess(
        self,
        config_script: str,
        outdir: str,
        extra_args: List[str],
        timeout: Optional[int] = None,
        volume_mounts: Optional[Dict[str, str]] = None,
    ) -> Tuple[Optional[subprocess.CompletedProcess], bool, float]:
        """Run a gem5 subprocess, handling timeouts.

        Returns:
            Tuple of (CompletedProcess or None, timed_out, execution_time).
        """
        if timeout is None:
            timeout = self.timeout_seconds

        os.makedirs(outdir, exist_ok=True)

        if self._mode == MODE_NATIVE:
            cmd = self._build_native_cmd(config_script, outdir, extra_args)
        elif self._mode == MODE_DOCKER_IMAGE:
            cmd = self._build_docker_image_cmd(
                config_script, outdir, extra_args, volume_mounts)
        elif self._mode == MODE_DOCKER_HOSTBIN:
            cmd = self._build_docker_hostbin_cmd(
                config_script, outdir, extra_args, volume_mounts
            )
        else:
            cmd = self._build_docker_cmd(
                config_script, outdir, extra_args, volume_mounts
            )

        # A container outlives the `docker run` client a timeout kills, and
        # a hung gem5 kept running in it (one per hung injection). Name it
        # so the timeout path can remove it.
        container = None
        if len(cmd) > 2 and cmd[0] == "docker" and cmd[1] == "run":
            import uuid
            container = f"hfim-gem5-{uuid.uuid4().hex[:12]}"
            cmd = cmd[:2] + ["--name", container] + cmd[2:]

        logger.info("Running gem5: %s", " ".join(cmd))
        start_time = time.monotonic()

        # Normally keep both streams file-backed, including during gem5's
        # teardown. The opt-in native full-system capture uses a continuously
        # drained stderr pipe to bound its on-disk files.
        stdout_log = os.path.join(outdir, "gem5_stdout.log")
        stderr_log = os.path.join(outdir, stderr_spill.LOG)
        native_fs = self._mode == MODE_NATIVE and bool(self.gem5_platform)
        spill = native_fs and os.environ.get("FIM_GEM5_STDERR_SPILL") == "1"
        try:
            if spill:
                result = stderr_spill.run(cmd, stdout_log, outdir, timeout)
            else:
                previous_spill = native_fs or stderr_spill.has_capture(outdir)
                guard = stderr_spill.legacy_capture(outdir) if previous_spill else nullcontext()
                with guard:
                    with open(stdout_log, "wb") as out_f, open(stderr_log, "wb") as err_f:
                        result = subprocess.run(cmd, stdout=out_f, stderr=err_f, timeout=timeout)
                    with open(stdout_log, "r", errors="replace") as f:
                        result.stdout = f.read()
                    with open(stderr_log, "r", errors="replace") as f:
                        result.stderr = f.read()
            elapsed = time.monotonic() - start_time
            logger.debug(
                "gem5 exited with code %d in %.1fs", result.returncode, elapsed
            )
            return result, False, elapsed

        except subprocess.TimeoutExpired as exc:
            elapsed = time.monotonic() - start_time
            logger.warning("gem5 subprocess timed out after %.1fs", elapsed)
            if container:
                subprocess.run(["docker", "rm", "-f", container],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60, check=False)
            # Kill any child processes that may linger
            if exc.stdout is not None or exc.stderr is not None:
                logger.debug(
                    "Partial stdout: %s",
                    (exc.stdout or b"")[:500] if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")[:500],
                )
            return None, True, elapsed

    def run_golden(
        self,
        benchmark_elf: str,
        max_instructions: int,
        output_dir: str,
        checkpoint_at_end: bool = True,
        timeout: Optional[int] = None,
        fim_init_addr: int = 0,
        fim_exit_addr: int = 0,
        state_dump_path: Optional[str] = None,
        observable_vars: Optional[str] = None,
    ) -> GoldenResult:
        """Run a golden (fault-free) simulation.

        Launches gem5 with fim_golden.py config, runs the benchmark to
        completion (or max_instructions), and creates a checkpoint.

        Args:
            benchmark_elf: Path to the benchmark ELF binary.
            max_instructions: Maximum instruction count (0 = run to completion).
            output_dir: Directory for gem5 output (m5out/, checkpoints/).
            checkpoint_at_end: Whether to checkpoint at program exit.
            timeout: Override default timeout in seconds.
            fim_init_addr: ELF address of `fim_init` symbol. When non-zero
                FIMController installs a RetiredInstsPC probe and snapshots
                committedInsts at first hit; the value lands in
                state_dump.json's `fim_init_icount`.
            fim_exit_addr: ELF address of `fim_exit` symbol. Same semantics.
            state_dump_path: Where FIMController should emit its state +
                window-anchor JSON. None = derive `<m5out_dir>/state_dump.json`.

        Returns:
            GoldenResult with reference output, instruction count, and
            checkpoint directory.

        Raises:
            FileNotFoundError: If golden config script is not set.
            RuntimeError: If gem5 subprocess fails unexpectedly.
        """
        if not self.golden_config:
            raise FileNotFoundError(
                "Golden config script path not set. "
                "Pass golden_config to GEM5Controller constructor."
            )

        m5out_dir = os.path.join(output_dir, "m5out")
        checkpoint_dir = os.path.join(output_dir, "checkpoints")

        # Ruby-topology golden. A multi-hart Ruby campaign's
        # reference run must be the same topology and CPU count as the
        # injection runs (the SE clone() contract needs the second CPU,
        # and cpu0's retired-instruction clock depends on the memory
        # model), so it runs fim_inject_ruby.py with the fault armed at
        # an instant the program never reaches. Single-CPU goldens take
        # the classic fim_golden.py route.
        ruby_golden = (
            self.num_cpus > 1
            and self._ruby_route()
        )
        if ruby_golden:
            config_script = self.inject_config
            checkpoint_at_end = False  # SE Ruby: no checkpoint restore path
            extra_args = [
                f"--cmd={benchmark_elf}",
                f"--cpu-type={self.cpu_model}",
                f"--mem-size={self.memory_size}",
                f"--num-cpus={self.num_cpus}",
                "--fault-type=ruby_directory",
                "--fault-target=ruby_directory",
                "--fault-mask=1",
                "--inject-at-instr=4000000000000",
                "--warmup-instr=0",
                "--ruby-target-addr=0x8",
                "--injection-report="
                + os.path.join(m5out_dir, "golden_unarmed_report.json"),
            ]
        else:
            config_script = self.golden_config
            extra_args = [
                f"--cmd={benchmark_elf}",
                # The CPU the gem5 View derives, the one the injections
                # run and the Golden Record names, so a cache target's
                # reference runs on the same CPU as its injections.
                f"--cpu-type={self.cpu_model}",
                f"--mem-size={self.memory_size}",
                f"--checkpoint-dir={checkpoint_dir}",
            ]
            if max_instructions > 0:
                extra_args.append(f"--max-insts={max_instructions}")

        if checkpoint_at_end:
            extra_args.append("--checkpoint-at-end")

        # Computation-window probes. We always set up the
        # state_dump path (golden needs it to capture observables AND
        # the icount fields). Symbols are passed in by the campaign
        # layer from the ELF parser; 0 disables the probe per the C++
        # contract.
        if state_dump_path is None:
            state_dump_path = os.path.join(m5out_dir, "state_dump.json")
        extra_args.append(f"--state-dump={state_dump_path}")
        if observable_vars:
            # The golden needs the same --observable-vars wiring
            # as injection runs, otherwise FIMController dumps state with
            # an empty variables block and the bridge produces a 0-variable
            # observable_state.json that silently masks every campaign row.
            extra_args.append(f"--observable-vars={observable_vars}")
        if fim_init_addr:
            extra_args.append(f"--fim-init-addr=0x{fim_init_addr:x}")
        if fim_exit_addr:
            extra_args.append(f"--fim-exit-addr=0x{fim_exit_addr:x}")

        # The machine the injections run: the clock and the caches, on
        # the Ruby route too, so the Ruby golden runs the campaign's cache
        # geometry and not gem5's stock Ruby one (64kB L1D, 2MB L2).
        extra_args.extend(self._machine_args())
        extra_args.extend(self._guest_output_args())
        # Mem-backend args. A single-CPU golden executes through
        # fim_golden.py, whose parser has no --mem-type (the Ruby-only arg
        # _mem_backend_args emits when is_ruby=True), so is_ruby is False
        # there. The multi-CPU Ruby-topology reference run (ruby_golden
        # above) is fim_inject_ruby.py with no fault armed, and takes the
        # Ruby args.
        extra_args.extend(self._mem_backend_args(is_ruby=ruby_golden))

        volume_mounts = {}
        elf_dir = os.path.dirname(os.path.abspath(benchmark_elf))
        if elf_dir:
            volume_mounts[elf_dir] = elf_dir
        # checkpoint_dir is a sibling of m5out_dir, NOT a
        # child. The default _build_docker_hostbin_cmd only bind-mounts
        # m5out_dir, so the C++ side fails to write the checkpoint
        # (which is what every subsequent injection restores from).
        # Explicitly add the parent so both m5out/ and checkpoints/ are
        # writable inside the container.
        if checkpoint_at_end:
            abs_ckp = os.path.abspath(checkpoint_dir)
            os.makedirs(abs_ckp, exist_ok=True)
            volume_mounts[abs_ckp] = abs_ckp
        # Same mem-backend INI mounts as run_injection, so DRAMsim3/NVMain
        # can open the config from inside the container.
        if self.mem_backend == "dramsim3" and self.dramsim3_ini:
            ini_dir = os.path.dirname(os.path.abspath(self.dramsim3_ini))
            if ini_dir:
                volume_mounts[ini_dir] = ini_dir
        if self.mem_backend == "nvmain" and getattr(self, "nvmain_config", None):
            nv_dir = os.path.dirname(os.path.abspath(self.nvmain_config))
            if nv_dir:
                volume_mounts[nv_dir] = nv_dir

        extra_args.extend(self.extra_args)

        result, timed_out, elapsed = self._run_subprocess(
            config_script=config_script,
            outdir=m5out_dir,
            extra_args=extra_args,
            timeout=timeout,
            volume_mounts=volume_mounts,
        )

        if timed_out:
            raise RuntimeError(
                f"Golden run timed out after {elapsed:.1f}s. A numeric timeout in "
                f"the campaign is also the Golden's wall cap: raise it, or reduce "
                f"max_instructions."
            )

        if self.gem5_platform and result:
            model_error = _model_stop_error(result.returncode, result.stderr or "")
            if model_error:
                raise RuntimeError(model_error)

        # gem5 v23 SE-mode hits a Py_FinalizeEx segfault at teardown
        # which produces returncode 127 even when the simulation ran
        # successfully (stats.txt + checkpoint both emit BEFORE the
        # teardown crashes). Mirror the run_injection tolerance: only fail
        # if stats.txt is missing/empty.
        stats_file = os.path.join(m5out_dir, "stats.txt")
        simout_file = os.path.join(m5out_dir, "simout")
        stats_ok = os.path.isfile(stats_file) and os.path.getsize(stats_file) > 0

        if result and result.returncode != 0 and not stats_ok:
            stderr_excerpt = (result.stderr or "")[:500]
            raise RuntimeError(
                f"Golden run failed with exit code {result.returncode} "
                f"AND no stats.txt: {stderr_excerpt}"
            )

        # Parse outputs
        stats = self.parse_stats(stats_file)
        # The guest's output, read as every injection's is (guest_output).
        guest = self.guest_output(m5out_dir, result)
        simout, output_comparable = guest.text, guest.comparable
        total_insts = int(stats.get("simInsts", 0))

        # Harvest fim_init / fim_exit committed-inst counts from
        # FIMController's state_dump.json. The SimObject's PC probe
        # gives the true workload window; `stats.txt::simInsts` also
        # counts loader + libc init + atexit noise.
        #
        # Schema invariants (see fim_controller.cc::dumpState):
        #   - state_dump.json's top-level keys include
        #     `fim_init_icount`, `fim_exit_icount`, `total_committed_insts`.
        #   - UINT64_MAX sentinel = probe didn't fire. Treat as "unset"
        #     and fall back to stats.txt::simInsts with a logged warning.
        fim_init_icount = 0
        # Track exit-probe-fired separately from
        # total_insts. fim_exit_icount stays None when the probe
        # didn't fire so downstream consumers don't read a value
        # that's actually just simInsts. total_insts still gets
        # tightened to the probe value when available so the
        # injection-window upper bound semantics are unchanged.
        fim_exit_icount: Optional[int] = None
        try:
            dump = _read_state_dump(state_dump_path)
            raw_init = dump.get("fim_init_icount", ICOUNT_UNSET)
            raw_exit = dump.get("fim_exit_icount", ICOUNT_UNSET)
            if raw_init != ICOUNT_UNSET:
                fim_init_icount = int(raw_init)
            else:
                logger.warning(
                    "Golden state_dump missing fim_init_icount - was the "
                    "workload built with the gem5-se fim_init stub? "
                    "Falling back to fim_init_icount=0 (entire run window)."
                )
            if raw_exit != ICOUNT_UNSET:
                fim_exit_icount = int(raw_exit)
                # Use exit's committed count as the upper bound of the
                # workload's instruction window - strictly tighter than
                # simInsts, which counts the atexit/_exit syscall path.
                total_insts = fim_exit_icount
            else:
                logger.warning(
                    "Golden state_dump missing fim_exit_icount - workload "
                    "may have crashed pre-exit. Falling back to "
                    "stats.txt::simInsts (=%d) as upper bound.",
                    total_insts,
                )
        except (FileNotFoundError, ValueError, KeyError) as e:
            logger.warning(
                "Could not harvest fim_init/fim_exit icount from %s (%s). "
                "Falling back to bounds [0, simInsts].",
                state_dump_path, e,
            )

        # A single-run golden is the reference every injection is judged
        # against: it must have run to fim_exit (the script's own cause,
        # printed only after the run got there), with the window's end and
        # the image's exit code. stats.txt alone, which a failed run writes
        # too, is not one. gem5's status is not read: its teardown may
        # fail after a good run, as the SE route tolerates above.
        if self.single_run:
            cause, golden_a0 = self._single_run_end(
                result.stdout if result else "", state_dump_path)
            problems = []
            if cause != EXIT_CAUSE_FIM_EXIT:
                problems.append("its exit cause is %s, not fim_exit" % (cause or "unknown"))
            if fim_exit_icount is None:
                problems.append("its state dump has no fim_exit_icount")
            if golden_a0 is None:
                problems.append("its state dump has no fim_exit_a0")
            if problems:
                stderr_excerpt = (result.stderr or "")[-500:] if result else ""
                raise RuntimeError(
                    "Single-run golden did not reach fim_exit: "
                    + "; ".join(problems) + (": " + stderr_excerpt if stderr_excerpt else ""))

        # A golden whose package writes the guest's output to its own file
        # (simout on a platform, guest_output_files on SE) and has none has
        # no output to compare the injections with; an empty output would
        # stand in for it.
        if output_comparable is False:
            stderr_excerpt = (result.stderr or "")[-500:] if result else ""
            names = "simout" if self.gem5_platform else ", ".join(self.guest_output_files)
            raise RuntimeError(
                f"Golden run published no guest output: no readable {names} in "
                f"{m5out_dir}, which the config script writes"
                + (": " + stderr_excerpt if stderr_excerpt else ""))

        return GoldenResult(
            output=simout,
            output_comparable=output_comparable,
            output_streams=guest.streams,
            total_instructions=total_insts,
            fim_init_icount=fim_init_icount,
            checkpoint_dir=checkpoint_dir,
            trace=stats,
            observable_state=None,
            fim_exit_icount=fim_exit_icount,
            # The golden's wall time, so `timeout: auto`
            # scales from it as on QEMU instead of falling to the floor.
            execution_time=elapsed,
        )

    @_owns_directory("output_dir")
    def run_injection(
        self,
        benchmark_elf: str,
        checkpoint_dir: str,
        fault_spec: FaultSpec,
        output_dir: str,
        timeout: Optional[int] = None,
        state_dump: bool = False,
        observable_vars: Optional[str] = None,
        dump_cache_dirty: bool = False,
        fim_init_addr: int = 0,
        fim_exit_addr: int = 0,
        # DRAM physics fault model + parameters.
        dram_error_model: str = "none",
        dram_multi_bit_count: int = 2,
        dram_row_size: int = 8192,
        dram_ecc_enabled: bool = False,
        # Cache ECC opt-in. Default off.
        cache_ecc_enabled: bool = False,
        cache_ecc_scope: str = "data",
        # ECC check-bit injection.
        check_bit_fault: bool = False,
        # Per-level ECC policy. None = inherit global.
        cache_ecc_policy_l1d: Optional[str] = None,
        cache_ecc_policy_l1i: Optional[str] = None,
        cache_ecc_policy_l2: Optional[str] = None,
        # Transient vs permanent fault re-application.
        fault_persistence: str = "transient",
        # Ruby coherence target address. Forwarded as
        # --ruby-target-addr=0x... to fim_inject_ruby.py only when
        # non-zero. Ignored by the classic fim_inject.py argparse,
        # so passing through unconditionally would error on it -
        # gate on the value being set.
        ruby_target_addr: int = 0,
        # Icount hang cutoff. Absolute instruction ceiling
        # (factor x golden_icount) at which gem5 stops the injection run and
        # reports exit cause max_insts - the native equivalent of the QEMU
        # icount-plugin hang trigger. 0 = no cutoff (run to completion). This is the gem5 resolution of hang_icount_factor; the QEMU
        # resolution is the plugin hang_icount arg. Same semantic, two
        # mechanisms.
        hang_max_insts: int = 0,
    ) -> InjectionRun:
        """Run a single fault injection.

        Launches gem5 with fim_inject.py config, restores from checkpoint,
        configures the FIMController SimObject with fault parameters, and
        runs to completion.

        Args:
            benchmark_elf: Path to the benchmark ELF binary.
            checkpoint_dir: Path to golden checkpoint directory.
            fault_spec: Fault specification (type, target, model, mask, timing).
            output_dir: Directory for this injection's gem5 output.
            timeout: Override default timeout in seconds.

        Returns:
            InjectionRun with execution outcome.

        Raises:
            FileNotFoundError: If inject config script is not set.
        """
        if not self.inject_config:
            raise FileNotFoundError(
                "Inject config script path not set. "
                "Pass inject_config to GEM5Controller constructor."
            )

        injection_report = os.path.join(output_dir, "injection_report.json")

        # Only request checkpoint restore when a checkpoint path is
        # actually provided. The campaign may leave checkpoint_dir empty;
        # --checkpoint-restore=1 with checkpoint-dir="" makes gem5
        # "restore from anywhere" and segfault in cache injection
        # campaigns, which need the warm cache state from real execution.
        extra_args = [
            f"--cmd={benchmark_elf}",
            f"--cpu-type={self.cpu_model}",
            f"--mem-size={self.memory_size}",
            f"--checkpoint-dir={checkpoint_dir}",
        ]
        if checkpoint_dir:
            extra_args.append("--checkpoint-restore=1")
        extra_args += [
            f"--fault-type={fault_spec.target_type}",
            f"--fault-target={fault_spec.target_name}",
            f"--fault-mask={fault_spec.fault_mask}",
            f"--fault-model={fault_spec.fault_model}",
            f"--inject-at-instr={fault_spec.instruction_count}",
            f"--warmup-instr={fault_spec.warmup_instructions}",
            f"--injection-report={injection_report}",
        ]
        # A memory fault writes exactly its memory_access_size bytes, at the
        # address or, with the random-DRAM fallback, at an address gem5
        # draws aligned to them.
        if getattr(fault_spec, "fault_size", None):
            extra_args.append(f"--fault-size={int(fault_spec.fault_size)}")

        # A single-run image's verdict is a0 at fim_exit, which only the
        # state dump carries: ask for it whether or not the campaign
        # observes any variable.
        if self.single_run:
            state_dump = True
        if state_dump:
            state_dump_path = os.path.join(output_dir, "state_dump.json")
            extra_args.append(f"--state-dump={state_dump_path}")

        if observable_vars:
            extra_args.append(f"--observable-vars={observable_vars}")

        if dump_cache_dirty:
            extra_args.append("--dump-cache-dirty")

        # DRAM physics fault model. The C++ FIMController
        # implements single_bit / multi_bit / row / retention against
        # the configured DRAM row size. Default "none" downgrades to
        # the standard memory-bit-flip path (still calls
        # applyDramFaultModel internally with model=single_bit).
        if dram_error_model and dram_error_model != "none":
            extra_args.append(f"--dram-error-model={dram_error_model}")
            if dram_error_model == "multi_bit":
                extra_args.append(f"--dram-mbu-count={dram_multi_bit_count}")
            if dram_error_model == "row":
                extra_args.append(f"--dram-row-size={dram_row_size}")
            if dram_ecc_enabled:
                extra_args.append("--dram-ecc")

        # Cache ECC opt-in. Only emit when enabled so ECC-off cache
        # campaigns carry no ECC flags on their cmdline.
        if cache_ecc_enabled:
            extra_args.append("--cache-ecc")
            extra_args.append(f"--cache-ecc-scope={cache_ecc_scope}")

        # Check-bit fault flag. Also auto-set by
        # fim_inject.py when fault_target starts with ecc_parity_.
        if check_bit_fault:
            extra_args.append("--check-bit-fault")

        # Per-level ECC policy. Only emit when set, so ECC-on
        # campaigns without a per-level policy carry no extra flags.
        for arg_name, val in (
            ("--cache-ecc-policy-l1d", cache_ecc_policy_l1d),
            ("--cache-ecc-policy-l1i", cache_ecc_policy_l1i),
            ("--cache-ecc-policy-l2", cache_ecc_policy_l2),
        ):
            if val:
                extra_args.append(f"{arg_name}={val}")

        # Fault persistence. "transient" (default) is
        # one-shot; "permanent" re-applies on every cycle (used for
        # stuck-bit-across-workload studies).
        if fault_persistence and fault_persistence != "transient":
            extra_args.append(f"--fault-persistence={fault_persistence}")

        # Pass window anchors so injection_report.json
        # carries fim_init_icount / fim_exit_icount. Useful for
        # diagnostics + symmetry with golden runs.
        if fim_init_addr:
            extra_args.append(f"--fim-init-addr=0x{fim_init_addr:x}")
        if fim_exit_addr:
            extra_args.append(f"--fim-exit-addr=0x{fim_exit_addr:x}")

        # Ruby coherence target address. Only emitted when
        # non-zero AND inject_config points at fim_inject_ruby.py.
        # The classic fim_inject.py's argparse doesn't accept this
        # flag, so gating prevents accidental crash on non-Ruby runs.
        if ruby_target_addr and self._ruby_route():
            extra_args.append(f"--ruby-target-addr=0x{ruby_target_addr:x}")

        if self.max_ticks > 0:
            extra_args.append(f"--max-ticks={self.max_ticks}")

        # Per-set/way cache targeting. The C++ side picks
        # random when the flags are absent.
        # When set, fim_inject.py is expected to forward to
        # FIMController params. Forwarding is harmless on older gem5.opt
        # builds that don't yet know the flag: fim_inject.py's argparse
        # would barf - so guard on the FaultSpec field being set.
        if getattr(fault_spec, "cache_set", None) is not None:
            extra_args.append(f"--cache-set={fault_spec.cache_set}")
        if getattr(fault_spec, "cache_way", None) is not None:
            extra_args.append(f"--cache-way={fault_spec.cache_way}")
        if getattr(fault_spec, "cache_byte", None) is not None:
            extra_args.append(f"--cache-byte={fault_spec.cache_byte}")
        if getattr(fault_spec, "dram_seed", None) is not None:
            extra_args.append(f"--dram-seed={fault_spec.dram_seed}")
        if getattr(fault_spec, "cache_valid_pick", None) is not None:
            extra_args.append(f"--cache-valid-pick={fault_spec.cache_valid_pick}")

        # The machine: the clock and the caches.
        extra_args.extend(self._machine_args())
        extra_args.extend(self._guest_output_args())
        # Mem-backend args (is_ruby: emit --mem-type for the
        # Ruby script; see _mem_backend_args docstring)
        extra_args.extend(self._mem_backend_args(
            is_ruby=self._ruby_route(),
            stats_dir=os.path.dirname(injection_report)))
        # Multi-hart Ruby (bare-metal SMP via the SE clone()
        # contract). Only the Ruby script accepts --num-cpus.
        if self.num_cpus > 1 and self._ruby_route():
            extra_args.append(f"--num-cpus={self.num_cpus}")
        # Pin the NVM tag-store stats next to the injection
        # artifacts. Without an explicit path the C++ side falls back to
        # its process CWD (inside the ephemeral runtime container), so
        # the JSON never reaches the host outdir.
        if self.mem_backend == "nvmain" and self._ruby_route():
            extra_args.append(
                "--nvmain-tag-store-output="
                f"{os.path.dirname(injection_report)}/tagstore_stats.json")

        volume_mounts = {
            checkpoint_dir: checkpoint_dir,
        }
        elf_dir = os.path.dirname(os.path.abspath(benchmark_elf))
        if elf_dir:
            volume_mounts[elf_dir] = elf_dir
        # Bind-mount the DRAMsim3 INI directory so the controller can
        # open() the config from inside the container at the same path.
        if self.mem_backend == "dramsim3" and self.dramsim3_ini:
            ini_dir = os.path.dirname(os.path.abspath(self.dramsim3_ini))
            if ini_dir:
                volume_mounts[ini_dir] = ini_dir
        # Same for NVMain.
        if self.mem_backend == "nvmain" and getattr(self, "nvmain_config", None):
            nv_dir = os.path.dirname(os.path.abspath(self.nvmain_config))
            if nv_dir:
                volume_mounts[nv_dir] = nv_dir
        # Bind-mount the per-injection output dir so state_dump.json and
        # injection_report.json land on the host file system (carries
        # the same fix that run_golden got for its checkpoint dir).
        abs_out = os.path.abspath(output_dir)
        if abs_out:
            volume_mounts[abs_out] = abs_out

        extra_args.extend(self.extra_args)
        # Arm the icount hang cutoff natively: gem5 stops at --max-insts and
        # reports max_insts, a TIMEOUT, matching SOFIA's hang detection.
        # The budget comes after the campaign's gem5_args: the
        # config script keeps the last --max-insts, so a --max-insts there
        # (0, or any other value) cannot lift the cutoff hang_icount_factor
        # asked for.
        if hang_max_insts > 0:
            extra_args.append(f"--max-insts={hang_max_insts}")

        uncleared = self._clear_attempt_records(output_dir)
        if uncleared:
            return InjectionRun(
                output="",
                exit_code=None,
                timed_out=False,
                crashed=False,
                execution_time=0.0,
                completed=False,
                error_message=("infrastructure failure: a record of the previous "
                               f"attempt could not be removed ({uncleared})"),
            )

        try:
            result, timed_out, elapsed = self._run_subprocess(
                config_script=self.inject_config,
                outdir=output_dir,
                extra_args=extra_args,
                timeout=timeout,
                volume_mounts=volume_mounts,
            )
        except stderr_spill.CaptureError as exc:
            ending = f" (gem5 exit {exc.returncode})" if exc.returncode is not None else ""
            if exc.timed_out:
                ending += " after the gem5 wall timeout"
            return InjectionRun(
                output="",
                exit_code=exc.returncode,
                timed_out=False,
                crashed=False,
                execution_time=exc.elapsed,
                completed=False,
                error_message=f"infrastructure failure: stderr capture failed{ending}: {exc}",
            )

        # Parse outputs even on timeout (partial output may exist)
        stats_file = os.path.join(output_dir, "stats.txt")
        stats = self.parse_stats(stats_file)

        # The guest's output, read as run_golden reads it (guest_output).
        guest = self.guest_output(output_dir, result)
        simout, output_comparable = guest.text, guest.comparable
        stdout = (result.stdout or "") if result else ""
        stderr = (result.stderr or "") if result else ""
        console = stdout + stderr
        model_error = (
            _model_stop_error(result.returncode, stderr)
            if self.gem5_platform and result else None
        )
        ecc_detected = bool(CACHE_ECC_DETECTION_LINE.search(stderr))
        ecc_stop = _ecc_detection_stop(stderr) if self.gem5_platform else None
        # The process status must agree with that stop, as for any failure:
        # a valid model stop record here, or _simulator_failure below.
        stopped_by_ecc = bool(ecc_stop) and _model_stop_is_valid(result.returncode, stderr)
        if model_error and not stopped_by_ecc:
            return InjectionRun(
                output=simout,
                exit_code=result.returncode,
                timed_out=False,
                crashed=False,
                execution_time=elapsed,
                completed=False,
                error_message=model_error,
                output_comparable=output_comparable,
                output_streams=guest.streams,
            )
        # Parse the simulator's stdout exit record before consulting the
        # legacy console fallback.
        exit_cause = self.explicit_exit_cause(stdout)
        # A single-run image: the end the script recorded, or the state
        # dump's exit record when gem5 lost that line (_single_run_end).
        record_a0 = None
        if self.single_run:
            exit_cause, record_a0 = self._single_run_end(
                stdout, os.path.join(output_dir, "state_dump.json"))
        no_record = exit_cause is None
        if exit_cause is None:
            exit_cause = self.get_exit_cause(console)

        # gem5 wrote its statistics: the run got to its end. Read before
        # the report joins the dictionary, which a run that died after the
        # fault landed also has.
        has_stats = bool(stats)
        # Merge injection report into stats if available
        report = self._read_injection_report(injection_report)
        if report:
            stats["injection_report"] = report

        exit_code = result.returncode if result else None
        # The run reached the instruction budget (hang_icount_factor; on a
        # full-system platform also a run that stopped committing, a trap
        # with no handler) or the tick limit. That is the hang QEMU's
        # icount cutoff reports: a timeout, never a completed run whose
        # output is compared (gem5 exits 0 there and writes stats).
        if exit_cause in HANG_EXIT_CAUSES:
            timed_out = True
        # A single-run image stopped at fim_exit: its exit code is a0
        # there (1 = the benchmark detected an error), as QEMU reads it at
        # the fim_exit breakpoint, not gem5's process status.
        fim_exit_a0 = None
        missing_a0 = False
        if exit_cause == EXIT_CAUSE_FIM_EXIT and state_dump:
            fim_exit_a0 = (record_a0 if self.single_run else self._read_fim_exit_a0(
                os.path.join(output_dir, "state_dump.json")))
            if fim_exit_a0 is not None:
                exit_code = fim_exit_a0
            # Stopped at fim_exit with no exit code read: nothing says
            # whether the image detected an error, so the run is not
            # compared (an infrastructure failure, below).
            missing_a0 = self.single_run and fim_exit_a0 is None
        # A run is "completed" when gem5's natural stats-dump fired AND the
        # FIMController wrote its injection report. Both artifacts are
        # written BEFORE the Py_FinalizeEx teardown segfault that gem5 v23
        # SE-mode hits on every run, so they're the reliable signal. The
        # older "Exiting @ tick" stdout check is unreliable - Py segfaults
        # before the print() reaches stdout. The statistics are gem5's own:
        # a report alone only says the fault landed. A single-run image
        # completed when it reached fim_exit with its exit code: its
        # statistics are written at every end, a limit included.
        if self.single_run:
            completed = (bool(report) and exit_cause == EXIT_CAUSE_FIM_EXIT
                         and fim_exit_a0 is not None)
        else:
            completed = has_stats and bool(report)
        # In SE, gem5 reports architectural faults through its own panic
        # and fatal diagnostics. On full-system platforms those diagnostics
        # describe the host process. A recorded guest exit probe independently
        # provides its verdict.
        simulator_failure = (
            _simulator_failure(result.returncode, stderr)
            if self.gem5_platform and result and fim_exit_a0 is None else None
        )
        # The abort is what the cache ECC's detection does to gem5, not a
        # fault of the simulator: the run ended there, a crash that the
        # recorded verdict turns into `detected`.
        if ecc_stop and simulator_failure and report:
            simulator_failure, stopped_by_ecc = None, True
        unconfirmed_access_error = (
            self.gem5_platform and result and fim_exit_a0 is None
            and not simulator_failure and not stopped_by_ecc
            and any(message in stderr for message in ACCESS_ERROR_DIAGNOSTICS)
            and not _exit_records(console)[0] and not GEM5_EXIT_PATTERN.search(console)
        )
        crashed = self._is_crash(exit_cause, exit_code, completed=completed)
        # fim_exit(code > 1) is the image's own crash code; QEMU counts it a
        # crash (classifier: exit_code > 1), and a completed gem5 run
        # would otherwise hide it.
        if fim_exit_a0 is not None and fim_exit_a0 not in (0, 1):
            crashed = True
        if stopped_by_ecc and fim_exit_a0 is None:
            crashed, completed, timed_out = True, False, False
        # A single-run image is judged at fim_exit, at a hang or at a
        # crash. One that ended otherwise (no record of its end at all, or
        # an end gem5 gives but no script recorded, such as gem5's own
        # simulate() limit or the guest's last thread exiting) never says
        # what the image computed: neither compared nor counted a crash.
        unrecorded_end = (
            self.single_run and bool(report) and not completed and not timed_out
            and not missing_a0 and not stopped_by_ecc
            and ((no_record and exit_cause == EXIT_CAUSE_UNKNOWN) or not crashed))

        # What the image computed does not matter to a detection: gem5 ended
        # cleanly, so the verdict in its log is the outcome.
        ecc_end = (ecc_detected and bool(report) and result.returncode == 0
                   and (unrecorded_end or missing_a0))
        if ecc_end:
            crashed, unrecorded_end, missing_a0 = True, False, False

        error_message = None
        # A run that timed out before the fault was written measured
        # nothing about the fault: an infrastructure failure (excluded
        # from a sampling rule's n), not a timeout.
        if simulator_failure:
            completed = crashed = timed_out = False
            detail = "" if report else " before any fault was written (no injection_report.json)"
            error_message = (
                f"infrastructure failure: gem5 process failed{detail} "
                f"(exit {result.returncode}): {simulator_failure}"
            )
        elif unconfirmed_access_error:
            completed = crashed = timed_out = False
            error_message = (
                "infrastructure failure: gem5 access error without corroborating"
                f" process status or guest end record (exit {result.returncode})"
            )
        elif timed_out and not report:
            timed_out = False
            error_message = (
                "infrastructure failure: the run timed out before any fault "
                "was written; no injection_report.json")
        # Every injection path writes injection_report.json
        # at the instant the fault lands, so a run with no report is a
        # run in which NO fault was written. Whatever happened next
        # (simulator abort inside the injector, target instruction never
        # reached, structure had no resident state) is a framework
        # outcome, not a silicon verdict: it must not become "masked"
        # (clean exit) or "crash" (abort). Hand the classifier its
        # infrastructure-failure marker.
        if error_message:
            pass
        elif unrecorded_end:
            crashed = False
            error_message = (
                "infrastructure failure: the run left no record of an end it is "
                "judged at (no fim_exit, limit or crash; exit cause: %s)" % exit_cause)
        elif missing_a0 and report:
            crashed = False
            error_message = (
                "infrastructure failure: the run stopped at fim_exit but its "
                "state dump holds no fim_exit_a0, the image's exit code")
        elif not timed_out and not report:
            error_message = self._no_report_message(
                crashed, stderr[:500])
        elif ecc_end:
            error_message = ("the cache ECC detected an error it cannot correct; "
                             f"the run left no fim_exit result (exit cause: {exit_cause})")
        elif stopped_by_ecc and fim_exit_a0 is None:
            error_message = ("the cache ECC detected an error it cannot correct; "
                             f"gem5 stopped on the error response (exit {result.returncode}): "
                             f"{ecc_stop}")
        elif (result and result.returncode != 0 and not timed_out
              and fim_exit_a0 is None):
            stderr_excerpt = _failure_excerpt(stderr)
            if completed:
                # gem5 v23 SE-mode atexit segfault - simulation finished and
                # stats.txt was written, but Py_FinalizeEx crashed during
                # interpreter teardown. Surface as a soft warning rather than
                # a hard crash so producer parsers run against the (valid) stats.
                error_message = (
                    "gem5 teardown noise (exit %d after successful run): %s"
                    % (result.returncode, stderr_excerpt)
                )
            else:
                error_message = stderr_excerpt

        # The integrity verdict, here where the sequential run and the
        # parallel workers both pass, so every gem5 run carries it. It
        # leads the error message, ahead of teardown noise.
        rejected = report_rejection(fault_spec, report)
        return InjectionRun(
            output=simout,
            exit_code=exit_code,
            timed_out=timed_out,
            hang_cutoff=(timed_out
                         and self._instruction_cutoff(stdout, hang_max_insts)),
            crashed=crashed,
            execution_time=elapsed,
            error_message=with_rejection(error_message, rejected),
            stats=stats,
            completed=completed,
            rejected=rejected,
            output_comparable=output_comparable,
            output_streams=guest.streams,
            simulator_abort=_simulator_abort(console),
        )

    @staticmethod
    def _instruction_cutoff(stdout: str, budget: int) -> bool:
        """True when the simulator's own records prove that the positive
        instruction budget ended a run that reported max_insts.

        The records are the lines _exit_records reads, the same lines the
        run's exit cause comes from; text that quotes a marker elsewhere
        in a line is no record. The proof is exactly one FIM_EXIT_CAUSE
        record whose cause is max_insts or gem5's own wording of the
        instruction limit, and exactly one FIM_TOTAL_INSTRUCTIONS record
        equal to the budget. Any other cause record, a second cause record
        (repeated or conflicting) or none proves nothing.

        A package can also report max_insts for another stop (a
        full-system script that ends a run with no commits for an interval
        does). On the calibrated single-issue CPU, gem5 services the budget
        event at the commit that brings the counter to the budget, so such
        a stop reports a smaller count. A total above the budget is left
        unconfirmed: a CPU that commits more than one instruction in a
        cycle can count past the budget before it stops, and nothing here
        assumes that every CPU stops on the exact count. No message text is
        read, so a package that words or names a stop differently gives the
        same answer. A missing, repeated, conflicting or non-integer count,
        or a display counter rounded in a statistics dump, proves nothing.
        """
        if budget <= 0:
            return False
        causes, totals = _exit_records(stdout)
        if len(causes) != 1 or causes[0].strip() not in INSTRUCTION_BUDGET_CAUSES:
            return False
        # Compare with the budget's decimal spelling. An oversized or
        # malformed counter must never interrupt result collection.
        return [total.strip() for total in totals] == [str(budget)]

    def _clear_attempt_records(self, output_dir: str) -> Optional[str]:
        """Remove what an earlier attempt left in a reused directory: its
        statistics, injection report, state dump and guest output. Each is
        written at one event of a run (the fault, fim_exit, the end), so a
        run that dies before that event would otherwise be read with the
        earlier attempt's file. The error text when one cannot be removed."""
        names = ["stats.txt", "injection_report.json", "state_dump.json", "simout",
                 *self.guest_output_files]
        for name in dict.fromkeys(names):
            try:
                os.unlink(os.path.join(output_dir, name))
            except FileNotFoundError:
                continue
            except OSError as exc:
                return f"{name}: {exc}"
        return None

    def _single_run_end(self, stdout: str, state_dump_path: str
                        ) -> Tuple[Optional[str], Optional[int]]:
        """(exit cause, a0) of a single-run image. The cause is the config
        script's FIM_EXIT_CAUSE line. Without it (gem5's stdout is a file,
        and a teardown that fails can lose its last lines), the state dump
        is the record: the FIMController writes it once, at the first
        commit of fim_exit, with that commit's count and a0, so a dump with
        fim_exit_icount set says the run reached fim_exit. None: nothing
        says how the run ended."""
        cause = self.explicit_exit_cause(stdout or "")
        try:
            dump = _read_state_dump(state_dump_path)
        except (OSError, ValueError):
            dump = {}
        a0 = _exit_a0(dump)
        icount = dump.get("fim_exit_icount")
        reached = (isinstance(icount, int) and not isinstance(icount, bool)
                   and icount != ICOUNT_UNSET)
        if cause is None and reached:
            cause = EXIT_CAUSE_FIM_EXIT
        return cause, a0

    @staticmethod
    def _read_fim_exit_a0(state_dump_path: str) -> Optional[int]:
        """fim_exit_a0 of a state dump (a0 at the first commit of
        fim_exit), or None when the dump or the value is missing."""
        try:
            dump = _read_state_dump(state_dump_path)
        except (OSError, ValueError):
            return None
        return _exit_a0(dump)

    def parse_stats(self, stats_file: str) -> Dict[str, str]:
        """Parse gem5 stats.txt into a dictionary.

        gem5 stats.txt format:
            simSeconds                                   0.000023
            simTicks                                        22968
            simInsts                                         5742

        Args:
            stats_file: Path to gem5 stats.txt file.

        Returns:
            Dict mapping stat names to their string values.
            Returns empty dict if file doesn't exist.
        """
        if not os.path.isfile(stats_file):
            logger.debug("Stats file not found: %s", stats_file)
            return {}

        stats = {}
        try:
            with open(stats_file, "r") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("---") or line.startswith("#"):
                        continue
                    match = STATS_PATTERN.match(line)
                    if match:
                        stats[match.group(1)] = match.group(2)
        except OSError as exc:
            logger.warning("Failed to read stats file %s: %s", stats_file, exc)

        return stats

    def _guest_output_args(self) -> List[str]:
        """The option that has the package's SE scripts write the program's
        own output to its files: passed only to a package that declares
        it, so an older package runs as it always ran."""
        return [self.guest_output_option] if self.reads_guest_files else []

    def guest_output(self, output_dir: str, result=None) -> GuestOutput:
        """The guest's output of a run. run_golden and run_injection both
        read it here, so the golden and every injection read it alike.

        Full-system platform: the script publishes the guest's UART in
        <outdir>/simout when the run ends (empty when the image printed
        nothing): one stream, compared byte for byte.

        SE on a package that declares guest_output: the program's stdout and
        stderr in their own files (the option is passed, _guest_output_args),
        two streams, compared each byte for byte.

        Either one without its files has no guest output: no text (gem5's
        console is host text; the guest's markers are never read there) and
        nothing to compare (False). Only the controller's own evidence (a0,
        a limit, a crash, the observables) can decide such a run.

        SE on a package without the declaration: main's order. A published
        simout (a config script that sets Process(output="simout")) when it
        holds anything, else gem5's console, which then carries the program's
        output among gem5's own lines (None: compared as text, as before)."""
        console = ((result.stdout or "") + (result.stderr or "")) if result else ""
        if self.gem5_platform or self.reads_guest_files:
            names = ["simout"] if self.gem5_platform else self.guest_output_files
            try:
                streams = []
                for name in names:
                    with open(os.path.join(output_dir, name), "rb") as fh:
                        streams.append(fh.read())
            except OSError as exc:
                logger.warning("No guest output (%s) in %s: %s",
                               ", ".join(names), output_dir, exc)
                return GuestOutput("", False)
            return GuestOutput("".join(_decode(s) for s in streams), True, tuple(streams))
        simout = self.get_uart_output(output_dir)
        return GuestOutput(simout if simout else console, None)

    def get_uart_output(self, output_dir: str) -> str:
        """Read simulated program output from gem5 simout file.

        In SE mode, gem5 captures stdout/stderr from the simulated
        process into the simout file in the output directory.

        Args:
            output_dir: gem5 output directory containing simout.

        Returns:
            Program output as a string, or empty string if not found.
        """
        simout_path = os.path.join(output_dir, "simout")
        if not os.path.isfile(simout_path):
            logger.debug("simout not found: %s", simout_path)
            return ""

        try:
            with open(simout_path, "r") as f:
                return f.read()
        except OSError as exc:
            logger.warning("Failed to read simout %s: %s", simout_path, exc)
            return ""

    @staticmethod
    def explicit_exit_cause(text: str) -> Optional[str]:
        """The cause of the first FIM_EXIT_CAUSE record of text, or None.

        A record is a line that begins with the marker (_exit_records, the
        lines _instruction_cutoff reads too): a marker quoted inside a
        wrapper's or a log's line is no record, so a banner that quotes an
        earlier run's fim_exit or max_insts can neither end nor time out
        this run. A marker with nothing after it is skipped. gem5's own
        wording of the instruction limit (a package older than 23.5.0
        prints it as the cause) is max_insts."""
        for cause in _exit_records(text)[0]:
            if cause:
                cause = cause.strip()
                if GEM5_MAX_INSTS_TEXT in cause:
                    return EXIT_CAUSE_MAX_INSTS
                return cause
        return None

    def get_exit_cause(self, simout_content: str) -> str:
        """Parse exit cause from gem5 simulation output.

        Checks for FIM_EXIT_CAUSE (from FIMController SimObject) first,
        then falls back to gem5's standard exit line.

        Known exit causes:
        - normal_exit: program exited cleanly
        - timeout: simulate() tick limit reached
        - max_insts: instruction count limit reached
        - injection_complete: FIMController finished injection + execution
        - unknown: no recognizable exit pattern

        Args:
            simout_content: Contents of gem5 simout file.

        Returns:
            Exit cause string.
        """
        if not simout_content:
            return EXIT_CAUSE_UNKNOWN

        # Check for FIM-specific exit cause first (from FIMController SimObject)
        explicit = self.explicit_exit_cause(simout_content)
        if explicit is not None:
            return explicit

        # Fall back to gem5 standard exit line
        for line in simout_content.splitlines():
            gem5_match = GEM5_EXIT_PATTERN.search(line)
            if gem5_match:
                cause = gem5_match.group(1).strip()
                if "exiting with last active thread context" in cause:
                    return EXIT_CAUSE_NORMAL
                if "simulate() limit reached" in cause:
                    return EXIT_CAUSE_TIMEOUT
                if GEM5_MAX_INSTS_TEXT in cause:
                    return EXIT_CAUSE_MAX_INSTS
                return cause

        # gem5 panic lines (no "Exiting @ tick" printed because the panic
        # aborts the simulation event loop). Bit-flips that turn a valid
        # register value into an unmapped pointer trip these on the next
        # load/store. Surface the panic text so _is_crash() classifies as
        # CRASH instead of falling through to UNKNOWN (which would mask the
        # fault as INFRASTRUCTURE_FAILURE or MASKED depending on classifier
        # state).
        for line in simout_content.splitlines():
            low = line.lower()
            if "panic:" in low or "fatal:" in low:
                return line.strip()

        return EXIT_CAUSE_UNKNOWN

    def _mem_backend_args(self, is_ruby: bool = False,
                          stats_dir: str = "") -> List[str]:
        """Build mem-backend CLI arguments for the gem5 Python config.

        Emits ``--mem-backend=...`` plus the optional
        ``--dramsim3-ini=...`` / ``--nvmain-config=...`` paths. When
        mem_backend is the default ``gem5_builtin``, no arg is emitted.

        On the Ruby config script (fim_inject_ruby.py), an
        nvmain backend additionally emits ``--mem-type=NVMainMemory`` --
        Ruby selects its directory backing store from --mem-type, and
        NVMainMemory is an AbstractMemory rather than a DRAMInterface.
        The classic script does NOT accept --mem-type (no
        addNoISAOptions), so this is gated on is_ruby.
        """
        if self.mem_backend == "gem5_builtin":
            return []
        out = [f"--mem-backend={self.mem_backend}"]
        if self.mem_backend == "dramsim3" and self.dramsim3_ini:
            out.append(f"--dramsim3-ini={self.dramsim3_ini}")
        if self.mem_backend == "nvmain" and self.nvmain_config:
            out.append(f"--nvmain-config={self.nvmain_config}")
            if is_ruby:
                out.append("--mem-type=NVMainMemory")
                # Close the StatsFile asymmetry: the classic path's
                # _build_mem_ctrl rewrites the NVMain config to point
                # StatsFile into gem5's outdir; on the Ruby path nobody
                # did, so NVMainStats.log (per-bank/endurance data) never
                # reached m5out. The --nvmain-* argv passthrough in
                # NVMainMemory.__init__ injects this key into the config.
                if stats_dir:
                    out.append(
                        f"--nvmain-StatsFile={stats_dir}/NVMainStats.log")
        return out

    def _cache_args(self) -> List[str]:
        """Build cache configuration CLI arguments. Ruby's protocol has an
        L2 whatever the board says."""
        return cache_args(self.cache_config, ruby=self._ruby_route())

    def _machine_args(self) -> List[str]:
        """The CPU clock (when stated) and the cache hierarchy, the same on
        the golden run and on every injection."""
        clock = [f"--cpu-clock={self.cpu_clock}"] if self.cpu_clock else []
        return clock + self._cache_args()

    def _ruby_route(self) -> bool:
        from fim.core.gem5_launch import is_ruby_script
        return is_ruby_script(self.inject_config)

    def _read_injection_report(self, report_path: str) -> Optional[Dict]:
        """Read JSON injection report from FIMController SimObject.

        The report contains: fault_type, target, fault_model, fault_mask,
        original_value, faulty_value, instruction_count, tick.

        Args:
            report_path: Path to injection_report.json.

        Returns:
            Parsed JSON dict, or None if file doesn't exist.
        """
        if not os.path.isfile(report_path):
            return None

        try:
            with open(report_path, "r") as f:
                return load_state_json(f)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Failed to read injection report %s: %s", report_path, exc
            )
            return None

    @staticmethod
    def _no_report_message(crashed: bool, stderr_excerpt: str) -> str:
        """Infrastructure-failure message for a run that wrote no
        injection_report.json (the fault was never written)."""
        why = ("simulator aborted before any fault was written"
               if crashed else
               "run finished without writing any fault (target never "
               "reached, or no resident state to flip)")
        msg = f"infrastructure failure: {why}; no injection_report.json"
        if stderr_excerpt:
            msg += f": {stderr_excerpt}"
        return msg

    @staticmethod
    def _is_crash(
        exit_cause: str,
        exit_code: Optional[int],
        completed: bool = False,
    ) -> bool:
        """Determine if the simulation result indicates a crash.

        A crash is indicated by:
        - Exit cause containing fault/panic/abort keywords (always)
        - Non-zero exit code WITHOUT a completed run (otherwise it's gem5 v23
          SE-mode teardown noise - Py_FinalizeEx segfaults *after* stats.txt
          has been dumped and "Exiting @ tick" has been printed).

        Args:
            exit_cause: parsed gem5 exit cause string
            exit_code: subprocess return code (None on timeout)
            completed: True iff stats.txt is non-empty AND simout shows
                       the "Exiting @ tick" line. Caller responsibility.
        """
        # The decision lives in the classifier; this wrapper keeps the
        # controller's call shape while every backend shares one rule.
        from fim.analysis.classifier import decide_crash
        return decide_crash(exit_code=exit_code, completed=completed,
                            exit_cause=exit_cause)

    def is_available(self) -> bool:
        """Check if gem5 is available (native binary or Docker)."""
        try:
            self._detect_execution_mode()
            return True
        except RuntimeError:
            return False
