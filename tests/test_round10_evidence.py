"""Round 10: a firmware entry visit before fim_init, and a witness that
cannot vouch for the injection stop.

Guests from the round 9 reviews, read at the injection hook itself:

- PREINIT (Codex): the loader starts on the target, visits it once before
  fim_init (s2 = 0, s0 set to 127 after it), then 1500 times inside the
  window, adding 1 to s0 each time. Window hit K reads s0 = 127 + K with
  s2 = 1. Round 9 took the reset visit for window hit 0: K = 0 injected
  before initialization, and K = 1, 999 stopped one visit early.
- RESET (Opus): the same with the visit counter before the branch: window
  hit K reads s0 = K + 1. Round 9 read s0 = K.
- ENTRY: the loader starts on fim_init itself, which is the target, so the
  first visit is window hit 0 (round 8): s0 = K on gdb's count as well.
- The closed-window guest of round 9 with the witness unable to say so at
  the injection stop: the closure record could not be written (a file
  size limit on QEMU), or the witness cannot be read. Round 9 took that as
  an open window and stopped during shutdown (s2 = 1).

K = 1000 runs on the plugin's trigger, the others on gdb's count.
"""
import os
from pathlib import Path

import pytest

from tests import test_round7_evidence as live
from tests import test_round9_evidence as r9

PREINIT = r"""
.option norvc
.text
.globl _start, target, fim_init, fim_exit
_start:
target:
    bnez s2, step
    li s0, 127
    li s1, 1500
    li s2, 1
    call fim_init
    j target
step:
    addi s0, s0, 1
    addi s1, s1, -1
    bnez s1, target
    li a0, 0
    call fim_exit
fim_init:
    ret
fim_exit:
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
1:  j 1b
"""

RESET = r"""
.option norvc
.text
.globl _start, fim_init, target, fim_exit
_start:
target:
    addi s0, s0, 1
    bnez s3, 2f
    li s3, 1
    li s2, 1
    jal ra, fim_init
2:  li s1, 1500
    bltu s0, s1, target
    jal ra, fim_exit
fim_init:
    ret
fim_exit:
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
1:  j 1b
"""


def _stop(tmp_path, monkeypatch, source, k, features=r9.COUNTS):
    monkeypatch.setattr(r9, "K", k)
    pc, result = r9._firmware_row(tmp_path, monkeypatch, source, "sifive_test",
                                  features, "x8")
    assert result.error_message is None, result.error_message
    assert (result.instruction_count, result.hit_instance) == (pc, k)
    assert [s["pc"] for s in r9._Hook.stops] == [pc]
    # K = 1000 is the plugin's (it fires on K itself), below it gdb's count.
    assert bool(r9._Hook.launches[0]) == (k >= 1000)
    return r9._Hook.stops[0]


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("k", [0, 1, 999, 1000])
def test_an_entry_visit_before_fim_init_is_not_a_window_hit(tmp_path, monkeypatch, k):
    stop = _stop(tmp_path, monkeypatch, PREINIT, k)
    assert (stop["s0"], stop["s2"]) == (127 + k, 1)    # f43ad1e: K=0 read s2=0


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("k", [0, 500, 1000])
def test_a_reset_visit_to_the_target_before_fim_init_is_not_a_window_hit(
        tmp_path, monkeypatch, k):
    stop = _stop(tmp_path, monkeypatch, RESET, k)
    assert (stop["s0"], stop["s2"]) == (k + 1, 1)     # f43ad1e: s0 = K


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("k", [0, 1, 999])
def test_a_loader_that_starts_on_fim_init_counts_that_visit(tmp_path, monkeypatch, k):
    stop = _stop(tmp_path, monkeypatch, r9.FW_ENTRY, k)
    assert stop["s0"] == k


def _quota_qemu(tmp_path, monkeypatch):
    """QEMU with a file size limit that fits "fired" and "released" in the
    witness but not the closure record; the plugin logs the failed write."""
    quota = len(b"fired pc_hit 1000\nreleased\n")
    wrapper = tmp_path / "qemu-system-riscv64"
    wrapper.write_text(f"""#!/usr/bin/env python3
import os, resource, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, ({quota}, {quota}))
os.execv({live.QEMU!r}, [{live.QEMU!r}] + sys.argv[1:])
""")
    wrapper.chmod(0o755)
    monkeypatch.setattr(live, "QEMU", str(wrapper))


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("case", ["write-failed", "unreadable"])
def test_a_witness_that_cannot_vouch_for_the_stop_refuses_it(tmp_path, monkeypatch, case):
    if case == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    if case == "write-failed":
        _quota_qemu(tmp_path, monkeypatch)
    pauses = []
    run = r9._Hook._run_to_plugin_trigger

    def pause(self, *args, **kwargs):
        done = run(self, *args, **kwargs)
        w = Path(self._stop_witness_path)
        pauses.append(w.read_text().splitlines())
        if case == "unreadable":
            w.chmod(0)        # the plugin keeps writing through its open fd
        return done

    monkeypatch.setattr(r9._Hook, "_run_to_plugin_trigger", pause)
    with pytest.raises(r9.CampaignExecutionError, match="infrastructure failure") as e:
        r9._firmware_row(tmp_path, monkeypatch, r9.FW_EXIT, "sifive_test",
                         r9.COUNTS, "x18")
    assert pauses and pauses[0] == ["fired pc_hit 1000", "released"]
    assert r9._Hook.stops == [], e.value     # f43ad1e: stopped with s2 = 1
    assert "unverified" in str(e.value), e.value
