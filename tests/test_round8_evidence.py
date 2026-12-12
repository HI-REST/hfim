"""Round 8: live accuracy at the edges of the golden window.

Three guests from the round 7 review, each with K = 1000 (zero-based: the
stop is before the 1001st execution, with exactly 1000 completed), read at
the injection hook itself:

- ENTRY: the target is fim_init's own first instruction, called 1500 times.
  The golden counts the first visit; the plugin counted it only from the
  second, and the counted stop certified s0 = 1001.
- CLOSE: the guest times visits 979 to 990 with rdtime. An early fire's hold
  at 984 sends it down the short path (990 visits) into fim_exit, which
  calls the target 100 more times with s2 = 1. The counted stop was
  certified there, during shutdown.
- REDRAW: the same guest with no calls in fim_exit. The stop at K never
  comes, and the row was redrawn to another PC and hit.

Each must stop on hit K inside the window (s0 = 1000, s2 = 0) as the same
fault, or be an infrastructure failure; never a certified stop elsewhere and
never another fault.
"""
import pytest

from tests import test_round7_evidence as live

ENTRY = r"""
.option norvc
.text
.globl _start
_start:
    li s0, 0
    li s1, 1500
loop:
    call fim_init
    addi s1, s1, -1
    bnez s1, loop
    li t0, 0x10000000
    li t1, 79
    sb t1, 0(t0)
    li t1, 75
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
    li a0,0
    call fim_exit
.globl fim_exit
fim_exit:
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
1:  j 1b
.globl fim_init
.globl target
fim_init:
target:
    addi s0, s0, 1
    ret

"""

CLOSING = r"""
.option norvc
.text
.globl _start
_start:
    li s0, 0
    li s2, 0
    call fim_init
    li s1, 978
1:  call target
    bltu s0, s1, 1b
    rdtime s3
    li s1, 990
2:  call target
    bltu s0, s1, 2b
    rdtime s4
    sub s4, s4, s3
    li t0, 3000
    bgeu s4, t0, end_work
    li s1, 1100
3:  call target
    bltu s0, s1, 3b
end_work:
    li a0, 0
    call fim_exit
.globl target
target:
    addi s0, s0, 1
    ret
.globl fim_init
fim_init:
    ret
.globl fim_exit
fim_exit:
    li s2, 1
    li s1, 100
4:  call target
    addi s1, s1, -1
    bnez s1, 4b
    li t0, 0x10000000
    li t1, 79
    sb t1, 0(t0)
    li t1, 75
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
5:  j 5b
"""

CLOSING_SHORT_MISS = r"""
.option norvc
.text
.globl _start
_start:
    li s0, 0
    li s2, 0
    call fim_init
    li s1, 978
1:  call target
    bltu s0, s1, 1b
    rdtime s3
    li s1, 990
2:  call target
    bltu s0, s1, 2b
    rdtime s4
    sub s4, s4, s3
    li t0, 3000
    bgeu s4, t0, end_work
    li s1, 1100
3:  call target
    bltu s0, s1, 3b
end_work:
    li a0, 0
    call fim_exit
.globl target
target:
    addi s0, s0, 1
    ret
.globl fim_init
fim_init:
    ret
.globl fim_exit
fim_exit:
    li s2, 1
    li s1, 100
4:  nop
    addi s1, s1, -1
    bnez s1, 4b
    li t0, 0x10000000
    li t1, 79
    sb t1, 0(t0)
    li t1, 75
    sb t1, 0(t0)
    li t1, 10
    sb t1, 0(t0)
    li t0, 0x100000
    li t1, 0x5555
    sw t1, 0(t0)
5:  j 5b
"""


COUNTS = {"pc_hit_trigger", "stop_witness", "pc_hit_count"}


class _Window(live._Reader):
    s2 = None

    def inject_fault(self, target, fault_model, bit_position=None):
        type(self).s2 = self.gdb.read_register("s2")
        return super().inject_fault(target, fault_model, bit_position)


@pytest.mark.live_simulator
@live.live
@pytest.mark.parametrize("source,features,path", [
    (ENTRY, COUNTS, "pc_hit_counted"),
    (ENTRY, {"pc_hit_trigger", "stop_witness"}, ""),   # older plugin: gdb counts it
    (CLOSING, COUNTS, "pc_hit_at_k"),
    (CLOSING_SHORT_MISS, COUNTS, "pc_hit_at_k"),
], ids=["entry", "entry-older-plugin", "closing", "closing-short-miss"])
def test_the_stop_is_hit_k_inside_the_window_as_the_same_fault(
        tmp_path, monkeypatch, source, features, path):
    monkeypatch.setattr(live, "K", 1000)
    monkeypatch.setattr(live, "_Reader", _Window)
    result = live._live_row(tmp_path, monkeypatch, source, 1, features)
    assert (result.hit_instance, result.actual_pc) == (1000, result.instruction_count)
    assert _Window.reached == [1000]          # entry: 1001 before the fix
    if source is not ENTRY:
        assert _Window.s2 == 0                # closing: 1, during shutdown
    assert result.stop_path == path
