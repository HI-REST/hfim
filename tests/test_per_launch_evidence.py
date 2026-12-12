# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a run reads about its own QEMU launch belongs to that launch.

- The output readers poll their pipes: select() refuses a descriptor at or
  above FD_SETSIZE, which a worker with many open files hands QEMU, and the
  reader then ended with nothing read while the run took the empty output
  as complete. A reader that ends on an error now leaves the output
  incomplete.
- A hang cutoff is read from this launch's stderr, marker and stop witness,
  never from a -D log: workers can share that file (one run took another's
  cutoff), QEMU expands a %d in its name, and under Docker it can be
  private to the container.
- A resume is answered by the result record carrying its MI token: a late
  ^running for an earlier fire-and-forget continue, read in the same batch
  as a ^error for this one, no longer hides the rejection.
"""

import os
import re
import resource
from unittest.mock import MagicMock, patch

import pytest

from fim.campaigns.base_campaign import CampaignExecutionError
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController


def _qemu(tmp_path, extra_args=()):
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    q = QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       docker_image="img", plugin_path="/opt/qemu/lib/libicount_breakpoint.so",
                       extra_args=list(extra_args), working_dir=str(tmp_path))
    q._build_qemu_command()  # as start() does: it reads the -d and -D arguments
    return q


# ---- C1: descriptors above FD_SETSIZE -------------------------------------

HIGH_FD = 1500


@pytest.fixture
def high_fd_limit():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = HIGH_FD + 64
    if hard != resource.RLIM_INFINITY and hard < want:
        pytest.skip(f"RLIMIT_NOFILE hard limit {hard} is below {want}")
    if soft == resource.RLIM_INFINITY or soft >= want:
        yield
        return
    resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_a_pipe_above_fd_setsize_is_read_to_its_end(tmp_path, high_fd_limit):
    r, w = os.pipe()
    os.dup2(r, HIGH_FD)
    os.close(r)
    os.write(w, b"ready\nDMR MISMATCH\n")
    os.close(w)
    q = _qemu(tmp_path)
    sink = []
    with os.fdopen(HIGH_FD, "rb", buffering=0) as stream:
        q._pump_lines(stream, sink)
    assert sink == ["ready\n", "DMR MISMATCH\n"]
    assert q._reader_errors == []


def test_a_reader_that_fails_leaves_the_output_incomplete(tmp_path):
    q = _qemu(tmp_path)
    q._reader_errors = []
    r, w = os.pipe()
    os.close(w)
    stream = os.fdopen(r, "rb", buffering=0)
    os.close(r)  # the descriptor is gone under the reader
    try:
        q._pump_lines(stream, [], wake_fd=None)
    finally:
        try:
            stream.close()
        except OSError:
            pass
    assert q._join_readers(deadline=0) is False


# ---- C2 and C3: cutoff evidence per launch ---------------------------------

@pytest.fixture
def campaign(tmp_path, monkeypatch):
    from fim.campaigns.base_campaign import BaseCampaign

    class C(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "x10")

    cfg = tmp_path / "c.yaml"
    cfg.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 1
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 2
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/gdb"
output_dir: "results"
""")
    elf = tmp_path / "build" / "test_benchmark" / "bin"
    elf.mkdir(parents=True)
    (elf / "test_benchmark.elf").write_bytes(b"\x7fELF")
    monkeypatch.chdir(tmp_path)
    with patch('fim.campaigns.base_campaign.QEMUController'), \
            patch('fim.campaigns.base_campaign.GDBController'), \
            patch('fim.campaigns.base_campaign.CheckpointManager'):
        c = C(str(cfg))
        c.setup()
    return c


CUTOFF = "[icount] HANG cutoff at instruction 100 (limit 100), terminating\n"


def test_another_workers_cutoff_in_a_shared_d_log_is_not_this_runs(campaign, tmp_path):
    """Worker A finished cleanly; worker B, sharing A's -D qemu.log, wrote
    its cutoff there before A was classified."""
    shared = tmp_path / "qemu.log"
    a = _qemu(tmp_path, ["-d", "guest_errors", "-D", str(shared)])
    a._stderr_lines = []
    witness = tmp_path / "fim_a.trigger.witness"
    witness.write_text("fired instruction 50\nreleased\n")
    shared.write_text("[icount] Hang cutoff: 100 (hang_trigger=/tmp/b.hang)\n" + CUTOFF)
    campaign.qemu = a
    campaign._hang_trigger_path = str(tmp_path / "a.hang")  # A's marker: never written
    campaign._stop_witness_path = str(witness)
    assert campaign._consume_hang_trigger() is False


def test_a_cutoff_with_a_pid_templated_d_log_is_read_from_the_witness(campaign, tmp_path):
    """QEMU expands -D qemu-%d.log to qemu-<pid>.log, and under Docker a -D
    path can be private to the container. Neither hides the cutoff: the
    plugin records it in this launch's witness."""
    q = _qemu(tmp_path, ["-D", str(tmp_path / "qemu-%d.log")])
    q._stderr_lines = []
    (tmp_path / "qemu-4242.log").write_text(CUTOFF)
    witness = tmp_path / "fim_c.trigger.witness"
    witness.write_text("fired instruction 50\nreleased\nhang 100\n")
    campaign.qemu = q
    campaign._hang_trigger_path = str(tmp_path / "no-directory" / "c.hang")
    campaign._stop_witness_path = str(witness)
    assert campaign._consume_hang_trigger() is True


def test_a_clean_run_whose_witness_has_no_hang_record_is_not_a_cutoff(campaign, tmp_path):
    q = _qemu(tmp_path)
    q._stderr_lines = []
    witness = tmp_path / "fim_d.trigger.witness"
    witness.write_text("fired instruction 50\nreleased\n")
    campaign.qemu = q
    campaign._hang_trigger_path = str(tmp_path / "d.hang")
    campaign._stop_witness_path = str(witness)
    assert campaign._consume_hang_trigger() is False


# ---- C4: a resume's own answer ---------------------------------------------

def _echoing_gdb():
    """A GDB that answers the earlier fire-and-forget continue late, in the
    same read as its ^error for the second one (the selected thread is
    already running). Tokens are echoed as GDB/MI does."""
    c = GDBController(gdb_binary="/usr/bin/gdb", timeout=1)
    c._gdbmi = MagicMock()
    c._connected = True
    sent = []

    def token_of(cmd):
        m = re.match(r"(\d+)-", cmd)
        return int(m.group(1)) if m else None

    def write(cmd, **kwargs):
        sent.append(cmd)
        if len(sent) == 1:
            return []  # GDB is descheduled: the ^running has not come yet
        return [
            {"type": "result", "message": "running", "payload": None,
             "token": token_of(sent[0]), "stream": "stdout"},
            {"type": "notify", "message": "running", "payload": {"thread-id": "all"},
             "token": None, "stream": "stdout"},
            {"type": "result", "message": "error", "token": token_of(cmd), "stream": "stdout",
             "payload": {"msg": "Cannot execute this command while the selected thread is running."}},
        ]

    c._gdbmi.write.side_effect = write
    c._gdbmi.get_gdb_response.return_value = []
    return c


def test_a_late_ack_does_not_hide_a_rejected_resume():
    gdb = _echoing_gdb()
    gdb.continue_async()
    with pytest.raises(GDBError) as exc:
        gdb.continue_execution(timeout=0.5)
    assert "GDB rejected the resume" in str(exc.value)


def test_a_late_ack_and_a_rejected_resume_is_an_infrastructure_failure(campaign):
    campaign.gdb = _echoing_gdb()
    campaign.gdb.continue_async()
    campaign.qemu.get_exit_status.return_value = (False, None)
    campaign.qemu.get_uart_output.return_value = ""
    campaign._timeout_s = lambda: 0.5
    with pytest.raises(CampaignExecutionError) as exc:
        campaign._execute_with_timeout()
    assert "infrastructure failure" in str(exc.value)
    assert "rejected the resume" in str(exc.value)


# ---- S2: the stop witness only for an image whose plugin has it ------------

FAKE_DOCKER = """#!/bin/sh
# Images: $FAKE_IMAGES/tags/<tag> holds the ID the tag names now, and
# $FAKE_IMAGES/ids/<id> the manifest that image carries.
# image inspect [--format {{.Id}}] <tag|id>: known when it resolves.
# run --rm --entrypoint cat <tag|id> <path>: prints that image's manifest.
resolve() {
  if [ -f "$FAKE_IMAGES/tags/$1" ]; then cat "$FAKE_IMAGES/tags/$1"
  elif [ -f "$FAKE_IMAGES/ids/$1" ]; then echo "$1"
  else return 1; fi
}
case "$1 $2" in
  "image inspect")
    eval img=\\${$#}
    id=$(resolve "$img") || exit 1
    [ "$3" = --format ] && echo "$id"
    exit 0 ;;
esac
if [ "$1" = run ]; then
  id=$(resolve "$5") || exit 1
  cat "$FAKE_IMAGES/ids/$id"
  exit 0
fi
exit 2
"""

OLD_IMAGE_MANIFEST = "plugin_features:\n  - prearm_icount\n  - pc_hit_trigger\n  - instrument_range\n"
NEW_IMAGE_MANIFEST = OLD_IMAGE_MANIFEST + "  - stop_witness\n"


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    """tag(name, manifest) points a tag at an image carrying manifest
    (its ID derived from the manifest), as `docker build -t` would."""
    import hashlib
    from fim.core import machine_binding
    bin_dir, images = tmp_path / "bin", tmp_path / "images"
    bin_dir.mkdir()
    (images / "tags").mkdir(parents=True)
    (images / "ids").mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_IMAGES", str(images))

    def tag(name, manifest):
        image_id = "sha256:" + hashlib.sha256(manifest.encode()).hexdigest()
        (images / "ids" / image_id).write_text(manifest)
        (images / "tags" / name).write_text(image_id + "\n")
        return image_id

    machine_binding.image_plugin_features.cache_clear()
    yield tag
    machine_binding.image_plugin_features.cache_clear()


def _package(image):
    from types import SimpleNamespace
    raw = {"plugin_features": ["prearm_icount", "pc_hit_trigger", "instrument_range",
                               "stop_witness"],
           "runtime": {"docker": {"image": image, "root": "/opt/qemu"}}}
    return SimpleNamespace(raw=raw, form="docker", image=image)


def test_an_image_with_the_older_plugin_is_not_asked_for_a_witness(campaign, fake_docker):
    """The pinned prebuilt image carries the older plugin and its own
    manifest does not list stop_witness: asking it for a witness that it
    ignores turned every good stop into an infrastructure failure."""
    fake_docker("hfim-sim-qemu:9.2.4", OLD_IMAGE_MANIFEST)
    features = campaign._package_plugin_features(_package("hfim-sim-qemu:9.2.4"))
    assert "stop_witness" not in features
    assert "pc_hit_trigger" in features


def test_an_image_built_with_the_witness_plugin_is_asked_for_one(campaign, fake_docker):
    fake_docker("hfim-sim-qemu:9.2.4", NEW_IMAGE_MANIFEST)
    assert "stop_witness" in campaign._package_plugin_features(_package("hfim-sim-qemu:9.2.4"))


@pytest.mark.parametrize("image_manifest,counted", [
    (NEW_IMAGE_MANIFEST, False),                          # witness, no count
    (NEW_IMAGE_MANIFEST + "  - pc_hit_count\n", True),
])
def test_an_image_is_asked_for_a_counted_stop_only_if_its_plugin_has_it(
        campaign, fake_docker, image_manifest, counted):
    """Round 7: target_pc_last= is new; an image whose own manifest does
    not list pc_hit_count is not sent it, whatever the checkout lists."""
    fake_docker("hfim-sim-qemu:9.2.4", image_manifest)
    package = _package("hfim-sim-qemu:9.2.4")
    package.raw["plugin_features"].append("pc_hit_count")
    features = campaign._package_plugin_features(package)
    assert "stop_witness" in features
    assert ("pc_hit_count" in features) is counted


def test_an_image_that_is_not_here_is_not_trusted_with_the_witness(campaign, fake_docker):
    assert "stop_witness" not in campaign._package_plugin_features(_package("absent:1"))


def test_a_tag_moved_to_another_image_is_read_again(campaign, fake_docker):
    """The answer was cached by tag for the whole process: a tag rebuilt
    onto an image without the witness plugin was still asked for one."""
    fake_docker("hfim-sim-qemu:9.2.4", NEW_IMAGE_MANIFEST)
    assert "stop_witness" in campaign._package_plugin_features(_package("hfim-sim-qemu:9.2.4"))
    fake_docker("hfim-sim-qemu:9.2.4", OLD_IMAGE_MANIFEST)
    assert "stop_witness" not in campaign._package_plugin_features(_package("hfim-sim-qemu:9.2.4"))


def test_the_campaign_launches_the_image_it_asked(campaign, fake_docker):
    """QEMU and GDB run the image ID the features were read from, so a tag
    moved between the question and the launch cannot swap the plugin."""
    asked = fake_docker("hfim-sim-qemu:9.2.4", NEW_IMAGE_MANIFEST)
    campaign._package_plugin_features(_package("hfim-sim-qemu:9.2.4"))
    campaign._qemu_docker_image = "hfim-sim-qemu:9.2.4"
    fake_docker("hfim-sim-qemu:9.2.4", OLD_IMAGE_MANIFEST)
    assert campaign._qemu_launch_image() == asked
