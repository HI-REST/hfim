# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Pytest configuration and local safety rails for the FIM test suite."""

import atexit
import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest


# Also keep explicit "pytest ." discovery out of private evidence and the
# hardware rig's device probes. Maintainers can still name individual paths.
collect_ignore = ["phases", "tests/hardware_live"]


def pytest_addoption(parser):
    parser.addoption("--with-maintainer", action="store_true",
                     help="include cross-repository and maintainer-only checks in full discovery")


def _include_maintainer(config):
    # Maintainer scripts name their test files or directories. Whole-suite discovery
    # needs an explicit opt-in, including when run as "pytest tests/".
    if config.getoption("--with-maintainer") or "maintainer" in config.option.markexpr:
        return True
    whole_suite = (config.rootpath, config.rootpath / "tests")
    return any(Path(arg).resolve() not in whole_suite for arg in config.args)


def pytest_ignore_collect(collection_path, config):
    # The template supplies this module's parametrization. Do not open its
    # campaign files while collecting standalone tests.
    if collection_path == config.rootpath / "tests/gt/test_template_repo.py":
        if not _include_maintainer(config):
            return True
    return None


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live_simulator: requires a live simulator or its result artifacts; "
        "select with -m live_simulator (one marked by_nodeid=True also runs when "
        "named by its exact pytest node)",
    )
    config.addinivalue_line(
        "markers",
        "golden_gate: run BaseCampaign.setup() through the Golden "
        "gate (on by default under tests/artifacts/)",
    )


def pytest_collection_modifyitems(config, items):
    """Make hardware/simulator tests opt-in rather than default work."""
    explicit_nodes = set()
    for arg in config.args:
        path, sep, name = arg.partition("::")
        if sep:
            explicit_nodes.add(((config.invocation_params.dir / path).resolve(), name))

    include_live = "live_simulator" in config.option.markexpr
    include_maintainer = _include_maintainer(config)
    selected, deselected = [], []
    for item in items:
        marker = item.get_closest_marker("live_simulator")
        named_live = marker and marker.kwargs.get("by_nodeid") and (item.path, item.name) in explicit_nodes
        if ((marker and not include_live and not named_live)
                or (item.get_closest_marker("maintainer") and not include_maintainer)):
            deselected.append(item)
        else:
            selected.append(item)
    if deselected:
        config.hook.pytest_deselected(items=deselected)
        items[:] = selected



# A second full run can put tens of gigabytes of swapped pages under cmux's
# application entry.  Keep the lock in the temporary directory so it never
# becomes a repository artifact.  Set HFIM_PYTEST_ALLOW_PARALLEL=1 only for an
# intentional parallel run of isolated tests.
_PYTEST_LOCK = None


_LOCK_HOLDER_ENV = "HFIM_PYTEST_LOCK_HOLDER"


def _take_test_run_lock() -> None:
    """Refuse a second concurrent pytest run from this checkout.

    A test may legitimately spawn its own `pytest` subprocess (e.g. to
    check `pytest --markers` output). That child inherits the parent's
    environment, so it is told the lock is already held on its behalf
    rather than made to fight its own parent for the same flock -- the
    lock's job is to stop a second unrelated run, not a self-test.
    """
    global _PYTEST_LOCK
    if (os.environ.get("HFIM_PYTEST_ALLOW_PARALLEL") == "1"
            or os.environ.get(_LOCK_HOLDER_ENV)
            or sys.platform == "win32"):
        return

    import fcntl

    root = str(Path(__file__).resolve().parent).encode()
    lock_name = "hfim-pytest-" + hashlib.sha256(root).hexdigest()[:16] + ".lock"
    lock_file = (Path(tempfile.gettempdir()) / lock_name).open("a+")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        pytest.exit(
            "another FIM pytest run is already active; wait for it or set "
            "HFIM_PYTEST_ALLOW_PARALLEL=1 for an intentional parallel run",
            returncode=2,
        )

    _PYTEST_LOCK = lock_file
    atexit.register(lock_file.close)
    # A pytest subprocess a test spawns inherits this and skips its own
    # lock attempt, rather than fighting its own parent for the same
    # flock (fcntl locks are not inherited by children; this env var is).
    os.environ[_LOCK_HOLDER_ENV] = "1"


def _start_macos_memory_watchdog(limit_bytes: int) -> None:
    """Stop pytest when macOS reports an excessive physical footprint."""
    limit_mb = limit_bytes // 1024**2
    # Some unit tests mock subprocess.run or Popen in the main thread.
    # Keep the watchdog independent of those mocks for the entire session.
    popen = subprocess.Popen

    def exit_for_memory_limit(_signum, _frame):
        pytest.exit(
            f"pytest exceeded its {limit_mb} MiB memory ceiling; "
            "set HFIM_PYTEST_MEMORY_LIMIT_GB higher only for a known large run",
            returncode=2,
        )

    signal.signal(signal.SIGUSR1, exit_for_memory_limit)

    def watch() -> None:
        while True:
            try:
                with popen(["/usr/bin/footprint", "-p", str(os.getpid())],
                           stdout=subprocess.PIPE, text=True) as probe:
                    output, _ = probe.communicate()
                if probe.returncode:
                    return
                match = re.search(r"Footprint:\s+(\d+)\s+MB", output)
                if match and int(match.group(1)) > limit_mb:
                    os.kill(os.getpid(), signal.SIGUSR1)
                    return
            except (OSError, subprocess.SubprocessError):
                # Diagnostics must never make an ordinary test run fail.
                return
            threading.Event().wait(2)

    threading.Thread(target=watch, name="hfim-pytest-memory-watchdog", daemon=True).start()


def _apply_memory_ceiling() -> None:
    """Cap pytest before a faulty test can exhaust the workstation.

    The default is 4 GiB.  Set HFIM_PYTEST_MEMORY_LIMIT_GB to a higher value
    for a known large simulator run, or to 0 to disable the ceiling.
    """
    raw_limit = os.environ.get("HFIM_PYTEST_MEMORY_LIMIT_GB", "4")
    try:
        limit_gb = float(raw_limit)
    except ValueError:
        pytest.exit(
            "HFIM_PYTEST_MEMORY_LIMIT_GB must be a number of GiB (or 0)",
            returncode=2,
        )
    if limit_gb <= 0 or sys.platform == "win32":
        return

    limit = int(limit_gb * 1024**3)
    if sys.platform == "darwin":
        # macOS Python reserves a very large virtual range at startup, so
        # RLIMIT_AS cannot be lowered safely here.  Watch physical footprint
        # instead-the number shown by macOS's out-of-application-memory alert.
        _start_macos_memory_watchdog(limit)
        return

    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if soft == resource.RLIM_INFINITY or soft > limit:
            resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except (ImportError, OSError, ValueError) as exc:
        pytest.exit(f"could not apply pytest memory ceiling: {exc}", returncode=2)


_take_test_run_lock()
_apply_memory_ceiling()


@pytest.fixture
def stub_gem5_binary(tmp_path, monkeypatch):
    """Satisfy native discovery in tests which inspect argv without running gem5."""
    binary = tmp_path / "gem5.opt"
    binary.touch()
    monkeypatch.setenv("FIM_GEM5_BINARY", str(binary))
    monkeypatch.delenv("FIM_GEM5_IMAGE", raising=False)
    return str(binary)


# ---------------------------------------------------------------------------
# Where the campaign results of the live tiers live on this machine.
#
# Many live-tier tests read real campaigns from a campaign repository (the
# repository you run `hfim run` in; its results/ holds what `hfim run`
# fetched). Name it with $HFIM_CAMPAIGN_REPO, or point at a results
# directory alone with $HFIM_CAMPAIGN_RESULTS. Without either, these tests
# skip and print the campaign that would produce what they read.
# ---------------------------------------------------------------------------

def campaign_repo(requires=None):
    """The campaign repository, or None.

    Pass `requires` (a path relative to the repository) to get None when
    the repository does not contain it.
    """
    explicit = os.environ.get("HFIM_CAMPAIGN_REPO")
    if not explicit:
        return None
    repo = Path(explicit).expanduser()
    if not repo.is_dir():
        return None
    if requires is not None and not (repo / requires).exists():
        return None
    return repo


def campaign_results():
    """The results directory of the campaign repository, or None."""
    explicit = os.environ.get("HFIM_CAMPAIGN_RESULTS")
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_dir() else None
    repo = campaign_repo()
    if repo is None:
        return None
    r = repo / "results"
    return r if r.is_dir() else None


def campaign_recipe(benchmark, label, **keys):
    """How to produce the campaign a live test reads, as the test prints it
    when the campaign is missing: the campaign file to write and the hfim
    command that runs it. The result directory is
    `<benchmark>_<label>_<timestamp>`, the name the test looks for."""
    def value(v):
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (list, tuple)):
            return "[" + ", ".join(str(x) for x in v) + "]"
        return str(v)
    name = f"{benchmark}_{label}"
    body = "\n".join(f"    {k}: {value(v)}"
                     for k, v in [("benchmark", benchmark), ("campaign_label", label),
                                  *keys.items()])
    return (f"write campaigns/{name}.yaml in the campaign repository:\n{body}\n"
            f"  run `hfim run --on <server> campaigns/{name}.yaml`, then set "
            f"HFIM_CAMPAIGN_REPO to that repository")


CAMPAIGN_REPO = campaign_repo()
CAMPAIGN_RESULTS = campaign_results()
CAMPAIGN_MISSING_REASON = (
    "campaign results not found: set HFIM_CAMPAIGN_REPO (or "
    "HFIM_CAMPAIGN_RESULTS) to the repository that ran the campaign"
)


# ---------------------------------------------------------------------------
# BaseCampaign.setup() binds the campaign to the Golden whose Input Record
# matches its Inputs, and refuses without one. Many unit tests build a
# campaign from a bare config and a hand-made golden/<benchmark>/ to test
# something else (ports, faultlists, timing),
# so for them setup() keeps the config's golden_dir. tests/artifacts/ and
# tests marked golden_gate run the real gate.
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _golden_gate_for_legacy_unit_tests(request, monkeypatch):
    path = str(getattr(request, "fspath", ""))
    if "tests/artifacts" in path.replace(os.sep, "/") or request.node.get_closest_marker("golden_gate"):
        return
    try:
        from fim.campaigns.base_campaign import BaseCampaign
    except Exception:
        return

    def _keep_config_golden_dir(self):
        self.golden_binding = None

    monkeypatch.setattr(BaseCampaign, "_bind_golden", _keep_config_golden_dir)


@pytest.fixture(autouse=True)
def _no_pinned_resolution_leaks():
    """A run pins its resolved configuration for the process; a test that
    runs one must not leave it for the next test."""
    yield
    from fim.core.configuration.resolver import unpin
    unpin()


@pytest.fixture(autouse=True)
def _package_index_offline(monkeypatch):
    """The package index from the built-in copy: no test reaches GitHub for
    it. A test of the fetch sets HFIM_INDEX_URL itself."""
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    from fim.install import index
    index._fetched.clear()
