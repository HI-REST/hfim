# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline native process, evidence and budget controls for gem5 stderr."""

import csv
import hashlib
import logging
import json
import os
from dataclasses import replace
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.sampling import outcome_counts
from fim.campaigns.gem5_parallel_runner import GEM5ParallelExecutor, build_worker_spec, controller_for
from fim.core import stderr_spill as spill
from fim.core.gem5_controller import FaultSpec
from fim.core.gem5_launch import Gem5Launch
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.scripts.run_campaign import CampaignRunner
from tests.test_gem5_campaign_loop import _make_campaign


WARNING = b"src/dev/isa_fake.cc:109: warn: Device system.membus.badaddr_responder accessed by read to address 0 size=4\n"
MARKER = b"FIM_SIMULATOR_STOP_V1 unmodeled_data_response\n"


def _capture(directory, data, *args):
    return _cli("capture", directory, *args, input=data)


def _cli(mode, directory, *args, **kwargs):
    return subprocess.run(
        [sys.executable, "-I", spill.__file__, mode, str(directory), *map(str, args)],
        capture_output=True, timeout=30, **kwargs,
    )


def _index(directory):
    return json.loads((directory / spill.INDEX).read_bytes())


@pytest.fixture
def native(tmp_path, monkeypatch):
    for name in ("FIM_GEM5_BINARY", "FIM_GEM5_IMAGE", "FIM_GEM5_STDERR_MAX_BYTES",
                 "FIM_GEM5_STDERR_MIN_FREE_BYTES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", "1")
    monkeypatch.setenv("SPILL_STUB", "normal")
    program = tmp_path / "unrelated-simulator"
    program.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f'''
        import json
        import os
        from pathlib import Path
        import signal
        import sys
        import time

        output = next(Path(a.split("=", 1)[1]) for a in sys.argv if a.startswith("--outdir="))
        mode = os.environ["SPILL_STUB"]
        (output / "injection_report.json").write_text(json.dumps({{
            "fault_mask": "0x1", "mask_source": "explicit", "instruction_count": 5,
        }}))
        if mode == "abort":
            # The fault landed, then the simulator died: no statistics, no
            # guest output and no record of the image's end.
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            sys.stderr.buffer.write(
                b"gem5.opt: src/mem/cache/base.cc:1100: Assertion `!is_error' failed.\\n"
                b"Program aborted at tick 1000\\n")
            sys.stderr.buffer.flush()
            os.abort()
        (output / "stats.txt").write_text("simInsts 10\\n")
        (output / "simout").write_text("guest answer\\n")
        (output / "state_dump.json").write_text(json.dumps({{
            "fim_init_icount": 1, "fim_exit_icount": 10,
            "fim_exit_a0": int(os.environ.get("SPILL_STUB_A0", "0")),
        }}))
        print("FIM_EXIT_CAUSE: fim_exit", flush=True)
        warning = {WARNING!r}
        marker = {MARKER!r}
        if mode in ("limit", "kill", "incompressible", "cap-only"):
            for _ in range(12):
                if mode == "incompressible":
                    sys.stderr.buffer.write(os.urandom(500000) + b"\\n")
                elif mode == "cap-only":
                    sys.stderr.buffer.write(warning * 5000)
                else:
                    sys.stderr.buffer.write(b"unchanged " + b"a" * 500000 + b"\\n")
        elif mode == "slow":
            # The image has ended and its records are written; gem5 is
            # still tearing down.
            (output / "writer-recorded").touch()
            time.sleep(float(os.environ["SPILL_STUB_DELAY"]))
            sys.stderr.buffer.write(b"normal stderr\\n")
        elif mode == "wall":
            sys.stderr.buffer.write(b"before wall timeout\\n")
            sys.stderr.buffer.flush()
            time.sleep(20)
        elif mode == "signal":
            sys.stderr.buffer.write(b"fatal line before signal\\n")
            sys.stderr.buffer.flush()
            os.kill(os.getpid(), signal.SIGTERM)
        elif mode in ("model", "duplicate", "mismatch", "malformed", "missing", "model-summary"):
            sys.stderr.buffer.write(warning * 45000)
            prefix = b"FIM_SIMULATOR_STOP_V1 " if mode != "model-summary" else b""
            if mode == "malformed":
                sys.stderr.buffer.write(prefix + b"unmodeled_unrecognized_response\\n")
            elif mode not in ("missing", "model-summary"):
                sys.stderr.buffer.write(marker * (2 if mode == "duplicate" else 1))
            status = 7 if mode == "mismatch" else 86
            sys.stderr.buffer.flush()
            (output / "writer-finished").touch()
            sys.exit(status)
        else:
            sys.stderr.buffer.write(b"normal stderr\\n")
        sys.stderr.buffer.flush()
        (output / "writer-finished").touch()
        sys.exit(0)
    '''))
    program.chmod(0o700)
    launch = Gem5Launch(
        gem5_binary=str(program), golden_config="unused", inject_config="unused",
        cpu_model="ArbitraryOutOfOrderCPU", cpu_clock=None, cache_config=None, memory_size="128MB",
        timeout_seconds=6, max_ticks=0, mem_backend="classic", dramsim3_ini=None,
        nvmain_config=None, num_cpus=1, docker_image=None,
        gem5_args=("--stop-at-fim-exit",), gem5_platform="external-kestrel",
    )
    return build_worker_spec(
        injection_id=1,
        fault_spec=FaultSpec(target_type="register", target_name="a0", fault_mask=1, fault_model="bit_flip", instruction_count=5),
        launch=launch, benchmark_elf=str(tmp_path / "dummy-elf"), checkpoint_dir="",
        timeout=6, campaign_output_dir=str(tmp_path), state_dump=True, observable_vars=None,
        fim_init_addr=0, fim_exit_addr=0,
    )


def _run(spec, *, pool=False):
    return GEM5ParallelExecutor(num_workers=1, _use_threads=not pool).run([spec])[0].run


def _excluded(run):
    assert not run.completed and not run.crashed and not run.timed_out and not run.hang_cutoff
    outcome = OutcomeClassifier(golden_output="guest answer\n").classify(
        output=run.output, timed_out=run.timed_out, crashed=run.crashed, exit_code=run.exit_code,
        completed=run.completed, error_message=run.error_message,
    )
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE
    assert outcome_counts([outcome.value])[1:] == (0, 1)


def test_small_capture_and_legacy_rerun(native, monkeypatch):
    out = Path(native.output_dir)
    run = _run(native, pool=True)
    assert run.completed and run.exit_code == 0
    assert (out / spill.LOG).read_bytes() == b"normal stderr\n"
    assert _index(out) == {
        "format": 1, "bytes": len(b"normal stderr\n"), "sidecar": False,
        "sha256": hashlib.sha256(b"normal stderr\n").hexdigest(),
    }
    assert _cli("restore", out).stdout == b"normal stderr\n"
    monkeypatch.setenv("SPILL_STUB", "model")
    assert _run(native).exit_code == 86
    assert (out / spill.FULL).is_file()
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", "0")
    monkeypatch.setenv("SPILL_STUB", "normal")
    assert _run(native).completed
    assert {p.name for p in out.glob("gem5_stderr*")} == {spill.LOG}
    assert _cli("restore", out).returncode != 0


def test_native_se_ignores_opt_in(native):
    launch = replace(native.launch, gem5_platform="", gem5_args=())
    se = replace(native, launch=launch)
    assert _run(se).completed
    out = Path(se.output_dir)
    assert (out / spill.LOG).read_bytes() == b"normal stderr\n"
    assert not (out / spill.INDEX).exists()


@pytest.mark.parametrize("reason", [
    b"unmodeled_data_response", b"unmodeled_store_response", b"unmodeled_cache_response",
])
def test_model_stop_exact_record_is_excluded_with_and_without_spill(native, monkeypatch, reason):
    program = Path(native.launch.gem5_binary)
    program.write_text(program.read_text().replace("unmodeled_data_response", reason.decode()))
    monkeypatch.setenv("SPILL_STUB", "model")
    out = Path(native.output_dir)
    for option in ("0", "1"):
        monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", option)
        run = _run(native, pool=True)
        _excluded(run)
        expected = MARKER.replace(b"unmodeled_data_response", reason)
        assert run.exit_code == 86
        assert run.error_message == (
            "infrastructure failure: gem5 model unavailable (exit 86): " + expected.decode().strip()
        )
        assert (out / spill.LOG).read_bytes().splitlines()[-1] == expected.strip()
        if option == "1":
            restoring = _cli("restore", out)
            assert restoring.returncode == 0, restoring.stderr
            assert restoring.stdout == WARNING * 45000 + expected
            assert _index(out)["sidecar"]


@pytest.mark.parametrize("scenario,status", [("missing", 86), ("duplicate", 86),
                                             ("malformed", 86), ("mismatch", 7)])
def test_bad_model_stop_cannot_override_a_guest_probe(native, monkeypatch, scenario, status):
    monkeypatch.setenv("SPILL_STUB", scenario)
    run = _run(native)
    _excluded(run)
    assert run.exit_code == status and "model stop record" in run.error_message


def test_known_warning_context_and_diagnostics_are_lossless(tmp_path):
    record = (b"src/mem/cache.cc:5: fatal: Received error response packet\n"
              b"Program aborted\n" + WARNING + b"--- BEGIN LIBC BACKTRACE ---\n")
    glued = WARNING.removesuffix(b"\n") + b" src/other.cc:1: panic: kept\n"
    stream = WARNING * 1200 + record + glued + WARNING * 7 + b"binary\xff\0"
    captured = _capture(tmp_path, stream, "--limit", 1024, "--head", 0)
    assert captured.returncode == 0, captured.stderr
    view = (tmp_path / spill.LOG).read_bytes()
    assert WARNING * 20 + record.splitlines(keepends=True)[0] in view
    assert b"Program aborted\n--- BEGIN LIBC BACKTRACE ---" not in view
    assert b"\n" + glued in view and view.endswith(b"binary\xff\0")
    index = _index(tmp_path)
    assert index["notable"][0]["offset"] == len(WARNING) * 1200
    restoring = _cli("restore", tmp_path)
    assert restoring.returncode == 0 and restoring.stdout == stream


@pytest.mark.parametrize("scenario,option,limit,detail", [
    ("incompressible", "MAX_BYTES", 1 << 20, "disk budget exceeded"),
    ("cap-only", "MAX_BYTES", 8192, "disk budget exceeded"),
    ("limit", "MAX_BYTES", 65536, "disk budget exceeded"),
    ("normal", "MIN_FREE_BYTES", 1 << 60, "filesystem reserve"),
])
def test_real_worker_excludes_complete_guest_when_capture_fails(
    native, monkeypatch, scenario, option, limit, detail
):
    monkeypatch.setenv("SPILL_STUB", scenario)
    monkeypatch.setenv(f"FIM_GEM5_STDERR_{option}", str(limit))
    run = _run(native)
    _excluded(run)
    assert run.exit_code == 0 and detail in run.error_message
    out = Path(native.output_dir)
    assert (out / "writer-finished").exists()
    assert (out / "state_dump.json").is_file()
    assert not (out / spill.INDEX).exists()
    assert (out / spill.INDEX_PART).exists()
    assert _cli("restore", out).returncode != 0
    if option == "MAX_BYTES":
        assert sum(p.stat().st_blocks * 512 for p in out.glob("gem5_stderr*")) <= limit


def test_growing_view_and_single_line_have_fixed_bounds(tmp_path):
    for data in ((b"x\n" * 4500000), (b"x" * (spill.MAX_VIEW + 1))):
        result = _capture(tmp_path, data)
        assert result.returncode == 1, result.stderr
        assert b"view exceeded" in result.stderr or b"line limit" in result.stderr
        assert not (tmp_path / spill.INDEX).exists()
        assert _cli("restore", tmp_path).returncode != 0
        assert sum(p.stat().st_size for p in tmp_path.glob("gem5_stderr*")) <= spill.DEFAULT_BUDGET


def test_killed_helper_never_breaks_the_writer_pipe(native, monkeypatch):
    launch = subprocess.Popen
    seen = []

    def killed(cmd, *args, **kwargs):
        process = launch(cmd, *args, **kwargs)
        if "_prepared" in cmd:
            process.kill()
            seen.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", killed)
    monkeypatch.setenv("SPILL_STUB", "kill")
    run = _run(native)
    _excluded(run)
    assert run.exit_code == 0 and "helper exit -9" in run.error_message
    assert seen and seen[0].poll() == -9
    out = Path(native.output_dir)
    assert (out / "writer-finished").exists()
    assert _cli("restore", out).returncode != 0


@pytest.mark.parametrize("mode,detail", [
    ("disk", "No space left"),
    ("bad-codec", "zstd error"),
    ("absent-codec", "missing zstd"),
])
def test_capture_helper_errors_propagate_through_worker(native, tmp_path, monkeypatch, mode, detail):
    module = Path(spill.__file__).resolve()
    fake = tmp_path / "capture-wrapper.py"
    fake.write_text(textwrap.dedent(f'''
        import importlib.util
        import errno
        import sys

        sys.dont_write_bytecode = True
        spec = importlib.util.spec_from_file_location("spill", {str(module)!r})
        spill = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(spill)
        if {mode!r} == "disk":
            def bad(*args):
                raise OSError(errno.ENOSPC, "No space left")
            spill._Budget.write = bad
        elif {mode!r} == "bad-codec":
            spill._Zstd.compress = lambda *args: b"bad frame"
        else:
            def bad(*args):
                raise spill.CaptureError("missing zstd")
            spill._Zstd.__init__ = bad
        sys.exit(spill.main())
    '''))
    real_popen = subprocess.Popen

    def substitute(cmd, *args, **kwargs):
        if "_prepared" in cmd:
            cmd = [*cmd]
            cmd[2] = str(fake)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", substitute)
    monkeypatch.setenv("SPILL_STUB", "cap-only")
    run = _run(native)
    _excluded(run)
    assert run.exit_code == 0 and detail in run.error_message
    out = Path(native.output_dir)
    assert (out / "writer-finished").exists()
    assert _cli("restore", out).returncode != 0


@pytest.mark.parametrize("enabled", ["1", "0"])
def test_a_rerun_never_reads_the_guest_exit_of_the_previous_attempt(native, monkeypatch, enabled):
    """A reused directory holds a completed attempt. The next one writes its
    fault, then gem5 aborts before the image ends: the earlier state dump,
    statistics and guest output are not this attempt's."""
    out = Path(native.output_dir)
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", enabled)
    monkeypatch.setenv("SPILL_STUB_A0", "1")
    first = _run(native)
    assert first.completed and first.exit_code == 1
    monkeypatch.setenv("SPILL_STUB", "abort")
    run = _run(native)
    _excluded(run)
    assert "gem5 process failed" in run.error_message and "Assertion" in run.error_message
    assert run.output == ""
    assert not any((out / name).exists() for name in ("state_dump.json", "stats.txt", "simout"))


@pytest.mark.parametrize("enabled", ["1", "0"])
def test_an_overlapping_attempt_is_refused_and_leaves_the_running_one_whole(native, monkeypatch, enabled):
    """A retry that starts while the first attempt still runs in the same
    directory (a job taken over too early) owns nothing there: it removes
    no record, launches no simulator, and the first attempt keeps its verdict."""
    import threading
    out = Path(native.output_dir)
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", enabled)
    monkeypatch.setenv("SPILL_STUB", "slow")
    monkeypatch.setenv("SPILL_STUB_A0", "1")
    monkeypatch.setenv("SPILL_STUB_DELAY", "2")
    first = []
    running = threading.Thread(target=lambda: first.append(_run(native)))
    running.start()
    try:
        for _ in range(200):
            if (out / "writer-recorded").exists():
                break
            time.sleep(0.05)
        assert (out / "writer-recorded").exists()
        monkeypatch.setenv("SPILL_STUB", "abort")
        retry = _run(native)
    finally:
        running.join()
    _excluded(retry)
    assert "owns the output directory" in retry.error_message
    assert first[0].completed and first[0].exit_code == 1 and first[0].output == "guest answer\n"
    assert (out / "writer-finished").exists()
    # The directory is free again: the next attempt runs and is judged alone.
    _excluded(_run(native))


@pytest.mark.parametrize("enabled", ["1", "0"])
def test_an_attempt_that_cannot_own_its_directory_removes_nothing(native, monkeypatch, enabled):
    """Ownership that fails for any reason but a filesystem without
    directory locks (here: no descriptor left) is a refusal, before any
    record of the earlier attempt is removed."""
    import errno
    out = Path(native.output_dir)
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", enabled)
    monkeypatch.setenv("SPILL_STUB_A0", "1")
    assert _run(native).completed
    (out / "writer-finished").unlink()
    kept = {name: (out / name).read_bytes()
            for name in ("stats.txt", "injection_report.json", "state_dump.json", "simout")}
    opening = os.open

    def exhausted(path, flags, *args, **kwargs):
        if flags & os.O_DIRECTORY:
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE), str(path))
        return opening(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(spill.os, "open", exhausted)
        patch.setenv("SPILL_STUB", "abort")
        run = _run(native)
    _excluded(run)
    assert "could not be owned" in run.error_message and "no gem5 was launched" in run.error_message
    assert not (out / "writer-finished").exists()
    assert {name: (out / name).read_bytes() for name in kept} == kept


def test_a_filesystem_without_directory_locks_runs_the_attempt_unowned(native, monkeypatch):
    """The one case with no ownership: the kernel says the filesystem has
    no locks for a directory. The attempt runs as it did before, and the
    bounded capture, which needs the lock, refuses."""
    import errno

    def unsupported(fd, operation):
        raise OSError(errno.ENOTSUP, os.strerror(errno.ENOTSUP))

    monkeypatch.setattr(spill.fcntl, "flock", unsupported)
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", "0")
    first = _run(replace(native, launch=replace(native.launch, gem5_platform="")))
    assert first.error_message is None or "owned" not in first.error_message
    assert (Path(native.output_dir) / "writer-finished").exists()
    monkeypatch.setenv("FIM_GEM5_STDERR_SPILL", "1")
    refused = _run(native)
    _excluded(refused)
    assert "stderr capture failed" in refused.error_message


def test_a_backup_reader_that_cannot_start_ends_the_attempt(native, monkeypatch):
    """Thread exhaustion at the capture's start: the helper is stopped and
    the attempt is excluded, with no simulator launched and nothing waiting
    on a pipe the parent still holds."""
    start = spill.threading.Thread.start

    def refuse(thread):
        if getattr(thread._target, "__name__", "") == "fallback":
            raise RuntimeError("can't start new thread")
        start(thread)

    def overdue(*_):
        raise TimeoutError("the capture waited on its helper")

    monkeypatch.setattr(spill.threading.Thread, "start", refuse)
    out = Path(native.output_dir)
    out.mkdir()
    previous = signal.signal(signal.SIGALRM, overdue)
    signal.alarm(20)
    try:
        with pytest.raises(spill.CaptureError, match="could not start"):
            controller_for(native)._run_subprocess("injection", str(out), [])
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    assert not (out / "writer-finished").exists()
    assert _cli("restore", out).returncode != 0
    run = _run(native)
    _excluded(run)
    assert "stderr capture failed" in run.error_message and "could not start" in run.error_message
    assert not (out / "writer-finished").exists()


def test_capture_preserves_wall_timeout_and_signalled_status(native, monkeypatch):
    out = Path(native.output_dir)
    controller = controller_for(native)
    monkeypatch.setenv("SPILL_STUB", "wall")
    result, timed_out, _ = controller._run_subprocess("injection", str(out), [], timeout=1)
    assert result is None and timed_out
    restored = _cli("restore", out)
    assert restored.returncode == 0 and restored.stdout == b"before wall timeout\n"
    monkeypatch.setenv("SPILL_STUB", "signal")
    result, timed_out, _ = controller._run_subprocess("injection", str(out), [])
    assert not timed_out and result.returncode == -signal.SIGTERM


def test_restore_refuses_corrupt_index_and_partial_or_damaged_sidecar(tmp_path):
    data = WARNING * 50000
    assert _capture(tmp_path, data).returncode == 0
    index_path = tmp_path / spill.INDEX
    index = _index(tmp_path)
    index_path.write_text(json.dumps({**index, "sha256": "0" * 64}))
    assert _cli("restore", tmp_path).returncode != 0
    index_path.write_text(json.dumps(index))
    (tmp_path / spill.INDEX_PART).touch()
    assert _cli("restore", tmp_path).returncode != 0
    (tmp_path / spill.INDEX_PART).unlink()
    path = tmp_path / spill.FULL
    original = path.read_bytes()
    path.write_bytes(original[:len(original) // 2])
    assert _cli("restore", tmp_path).returncode != 0
    path.write_bytes(original)
    assert _cli("restore", tmp_path).stdout == data


class _Partial:
    """A raw output that takes at most `step` bytes of each write."""

    def __init__(self, step):
        self.step, self.data = step, bytearray()

    def write(self, block):
        taken = bytes(block[:self.step])
        self.data.extend(taken)
        return len(taken)

    def flush(self):
        pass


@pytest.mark.parametrize("data", [b"plain line\n" * 9000, WARNING * 50000])
def test_restore_writes_every_byte_or_fails(tmp_path, data):
    """An unbuffered output (python -u, a pipe, a file at its size limit)
    may take part of a write: restore finishes the block or fails."""
    assert _capture(tmp_path, data).returncode == 0
    partial = _Partial(4093)
    spill._restore(tmp_path, partial)
    assert bytes(partial.data) == data
    with pytest.raises(spill.CaptureError, match="restore output"):
        spill._restore(tmp_path, _Partial(0))

    import resource
    target = tmp_path / "restored"

    def limit():
        resource.setrlimit(resource.RLIMIT_FSIZE, (8192, 8192))

    with target.open("wb") as output:
        restoring = subprocess.run(
            [sys.executable, "-u", "-I", spill.__file__, "restore", str(tmp_path)],
            stdout=output, stderr=subprocess.PIPE, timeout=30, preexec_fn=limit)
    assert target.stat().st_size == 8192
    assert restoring.returncode != 0 and b"stderr capture:" in restoring.stderr


@pytest.mark.parametrize("workers,scenario,expected", [
    (1, "model", "86"),
    (2, "model", "86"),
    (2, "incompressible", "0"),
    (2, "normal", "0"),
])
def test_campaign_serializes_and_excludes_capture_and_model_failures(
    native, tmp_path, monkeypatch, workers, scenario, expected
):
    """Use the gem5 campaign loop and CSV writer after real native stand-ins."""
    campaign, _ = _make_campaign(tmp_path)
    campaign.config = dict(campaign.config, num_workers=workers)
    campaign.output_dir = str(tmp_path)
    sim = Gem5SimulatorController()
    sim._config = campaign.config
    sim._launch = native.launch
    sim._gem5 = controller_for(native)
    sim._fim_init_addr = sim._fim_exit_addr = 0
    sim._campaign_root = campaign.output_dir
    sim._benchmark_elf = native.benchmark_elf
    campaign._sim_controller = sim
    monkeypatch.setenv("SPILL_STUB", scenario)
    if scenario == "incompressible":
        monkeypatch.setenv("FIM_GEM5_STDERR_MAX_BYTES", str(1 << 20))
    if scenario == "normal":
        monkeypatch.setenv("FIM_GEM5_STDERR_MIN_FREE_BYTES", str(1 << 60))
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.classifier = OutcomeClassifier(golden_output="guest answer\n")
    runner.output_dir = str(tmp_path)
    runner.logger = logging.getLogger(__name__)
    runner._save_metadata = lambda rows: None

    results = campaign.run()
    runner._apply_classification(results)
    runner._save_results(results)
    with (tmp_path / "injections.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 2
    for row in rows:
        assert row["exit_code"] == expected
        assert row["outcome"] == "infrastructure_failure"
        assert row["timed_out"] == row["hang_cutoff"] == "False"
        if scenario == "model":
            assert row["error_message"] == (
                "infrastructure failure: gem5 model unavailable (exit 86): " + MARKER.decode().strip()
            )
        elif scenario == "incompressible":
            assert "disk budget exceeded" in row["error_message"]
        else:
            assert "filesystem reserve" in row["error_message"]
    assert outcome_counts([row["outcome"] for row in rows])[1:] == (0, 2)


def test_filesystem_reservation_serializes_concurrent_writers(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    if not hasattr(os, "posix_fallocate"):
        pytest.skip("test uses Linux block allocation")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    paths = [first / spill.FULL_PART, second / spill.FULL_PART]
    block = os.statvfs(tmp_path).f_frsize
    floor = 10 * block

    def free(_):
        allocated = sum(path.stat().st_blocks * 512 for path in paths if path.exists())
        return SimpleNamespace(f_frsize=block, f_bavail=(floor + block - allocated) // block)

    def allocate(path):
        budget = spill._Budget(path.parent, 3 * block, floor)
        try:
            with path.open("xb", buffering=0) as file:
                budget.write(file, spill.FULL_PART, b"x" * block)
        except spill.CaptureError as exc:
            assert "filesystem reserve" in str(exc)
            return False
        return True

    monkeypatch.setattr(os, "statvfs", free)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(allocate, paths)) == [False, True]
    assert sum(path.stat().st_blocks * 512 for path in paths) == block
