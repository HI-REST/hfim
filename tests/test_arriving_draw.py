# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""target_core: arriving with several harts at the point on QEMU: the hart
is drawn from (campaign seed, injection_id), the same in every process and
version, spread over the harts there, and from no shared generator, so the
rest of the row is drawn as before."""
import hashlib
import logging
import os
import subprocess
import sys
from collections import Counter

import pytest

from fim.campaigns.base_campaign import BaseCampaign, InjectionResult, _arriving_draw
from fim.utils.prng import SeededPRNG

POINT = 0x800002b4


class _Gdb:
    """The PolarFire's threads at a stop: the E51 (process 1) and four U54
    (process 2), `pcs` the U54s' pcs and `current` the stopped one."""

    def __init__(self, pcs, current):
        self.table = [{"id": "1", "target_id": "Thread 1.1 (harts[0])", "pc": 0x1000,
                       "current": False}]
        self.table += [{"id": str(k + 2), "target_id": f"Thread 2.{k + 2} (harts[{k}])",
                        "pc": pc, "current": k == current} for k, pc in enumerate(pcs)]

    def thread_table(self):
        return self.table


class _Harness:
    campaign_spec = BaseCampaign.campaign_spec

    def __init__(self, pcs, current, injection_id, pause, seed=1234):
        self.config = {"seed": seed, "num_cores": 5, "target_cluster": 1,
                       "target_core": "arriving", "injection_mode": "breakpoint"}
        self.logger = logging.getLogger("t")
        self.gdb = _Gdb(pcs, current)
        self._last_actual_pc = POINT
        self._stop_by_pause = pause
        self._row_injection_id = injection_id


def _arrival(pcs, current, injection_id, pause=True, seed=1234):
    h = _Harness(pcs, current, injection_id, pause, seed)
    BaseCampaign._record_arrival(h)
    return h._last_arrival


def test_the_draw_is_pinned():
    # sha256 of "seed:arriving-hart:id": these values hold in every Python
    # version and process; a change here changes every replayed campaign.
    assert [_arriving_draw(1234, i, 2) for i in range(1, 11)] == [0, 0, 0, 1, 1, 0, 1, 0, 1, 1]
    assert [_arriving_draw(1234, i, 3) for i in range(1, 11)] == [2, 2, 0, 0, 0, 0, 1, 2, 2, 1]
    d = hashlib.sha256(b"1234:arriving-hart:7").digest()
    assert _arriving_draw(1234, 7, 3) == int.from_bytes(d[:8], "big") % 3


def test_the_draw_does_not_depend_on_the_process():
    code = ("from fim.campaigns.base_campaign import _arriving_draw as d;"
            "print([d(1234, i, 3) for i in range(1, 200)])")
    outs = set()
    for hashseed in ("0", "1", "4242"):
        env = dict(os.environ, PYTHONHASHSEED=hashseed)
        out = subprocess.run([sys.executable, "-c", code], env=env, check=True,
                             capture_output=True, text=True).stdout.strip().splitlines()[-1]
        outs.add(out)
    assert outs == {str([_arriving_draw(1234, i, 3) for i in range(1, 200)])}


def test_the_same_seed_and_id_give_the_same_hart():
    pcs = [POINT, 0x80001234, POINT, POINT]
    for i in range(1, 50):
        assert _arrival(pcs, 1, i) == _arrival(pcs, 3, i)
    # Another seed gives another sequence.
    assert [_arriving_draw(1, i, 3) for i in range(1, 50)] != \
           [_arriving_draw(1234, i, 3) for i in range(1, 50)]


@pytest.mark.parametrize("pcs, harts", [
    ([POINT, 0x80001234, POINT, 0x80000020], (0, 2)),
    ([POINT, POINT, 0x80001234, POINT], (0, 1, 3)),
])
def test_ids_spread_over_the_harts_at_the_point(pcs, harts):
    n = 3000
    counts = Counter(_arrival(pcs, 1 if 1 not in harts else 2, i)[0] for i in range(1, n + 1))
    assert set(counts) == set(harts)
    expected = n / len(harts)
    chi2 = sum((counts[h] - expected) ** 2 / expected for h in harts)
    assert chi2 < 13.8          # p = 0.001 with 2 degrees of freedom
    # Not a block of one hart then the other.
    picks = [_arrival(pcs, 1 if 1 not in harts else 2, i)[0] for i in range(1, 101)]
    assert sum(a != b for a, b in zip(picks, picks[1:])) > 30


def test_the_hart_gdb_stopped_on_at_the_point_is_kept():
    pcs = [POINT, 0x80001234, POINT, POINT]
    assert {_arrival(pcs, 2, i, pause=False)[0] for i in range(1, 200)} == {2}
    # After the plugin's pause GDB's current thread does not choose.
    assert {_arrival(pcs, 2, i, pause=True)[0] for i in range(1, 200)} == {0, 2, 3}
    # A GDB stop on a hart off the point draws among those at it.
    assert {_arrival(pcs, 1, i, pause=False)[0] for i in range(1, 200)} == {0, 2, 3}


def test_one_hart_at_the_point_draws_nothing():
    h = _Harness([0x80000020, POINT, 0x80001234, 0x80000024], 3, None, True)
    del h._row_injection_id          # no id needed: there is nothing to draw
    BaseCampaign._record_arrival(h)
    assert h._last_arrival == (1, "1")


def test_the_draw_takes_nothing_from_the_campaign_prng():
    h = _Harness([POINT, POINT, POINT, POINT], 0, 5, True)
    h.prng = SeededPRNG(1234)
    before = h.prng.get_state()
    BaseCampaign._record_arrival(h)
    assert h.prng.get_state() == before
    # The row keeps every other column: only target_core / arrival_core
    # come from the draw, harts_at_pc names every hart there.
    h._spec_target_core = BaseCampaign._arriving_hart(h)
    r = InjectionResult(5, POINT, "register", "x10", 0x10, 0x18, 3)
    BaseCampaign._stamp_target_core(h, r)
    assert (r.instruction_count, r.target_name, r.bit_position, r.original_value,
            r.faulty_value) == (POINT, "x10", 3, 0x10, 0x18)
    hart = _arriving_draw(1234, 5, 4)
    assert (r.target_core, r.arrival_core, r.harts_at_pc) == (hart, hart, "0;1;2;3")
