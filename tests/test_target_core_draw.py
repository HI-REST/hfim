# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""target_core picks the hart a multicore campaign injects into: one hart,
a list the injections are drawn from, or random (every hart of
target_cluster, the default with num_cores > 1). The drawn hart travels
in the faultlist and reaches gdb and the CSV row."""
import logging
from collections import Counter

import pytest

from fim.campaigns.base_campaign import (
    BaseCampaign, CampaignSetupError, FaultSpec, InjectionResult,
)
from fim.campaigns.faultlist_builder import FaultlistBuilder
from fim.utils import board
from fim.utils.config import ConfigValidationError, validate_config
from fim.utils.prng import SeededPRNG as PRNG

POLARFIRE = (
    "cpu:\n  clusters: 2\n  harts:\n"
    "    - {hart: 0, cluster: 0}\n"
    "    - {hart: 1, cluster: 1}\n    - {hart: 2, cluster: 1}\n"
    "    - {hart: 3, cluster: 1}\n    - {hart: 4, cluster: 1}\n"
)


def _board(tmp_path, text):
    path = tmp_path / "board.yaml"
    path.write_text(text)
    return str(path)


def _cfg(**kw):
    cfg = {"benchmark": "b", "seed": 7, "num_injections": 4,
           "fault_model": "single_bit_flip", "target_types": ["register"],
           "target_registers": ["x10"], "timeout": 10}
    cfg.update(kw)
    return cfg


# -- which harts ----------------------------------------------------------

def test_fixed_and_listed_harts_are_taken_as_given():
    assert board.core_candidates({"num_cores": 4, "target_core": 2}) == [2]
    assert board.core_candidates({"num_cores": 4, "target_core": [0, 3]}) == [0, 3]


def test_single_core_has_one_hart():
    assert board.core_candidates({}) == [0]
    assert board.core_candidates({"num_cores": 1, "target_core": "random"}) == [0]


def test_random_on_a_single_cluster_machine_is_every_hart():
    assert board.core_candidates({"num_cores": 3}) == [0, 1, 2]


def test_random_on_a_multicluster_board_uses_its_harts(tmp_path):
    spec = _board(tmp_path, POLARFIRE)
    cfg = {"board_spec": spec, "num_cores": 5, "target_cluster": 1}
    assert board.core_candidates(cfg) == [0, 1, 2, 3]
    assert board.core_candidates({**cfg, "target_cluster": 0}) == [0]


def test_random_on_a_multicluster_board_without_clusters_per_hart(tmp_path):
    spec = _board(tmp_path, "cpu:\n  clusters: 2\n")
    with pytest.raises(ValueError, match="which harts are in cluster 1"):
        board.core_candidates({"board_spec": spec, "num_cores": 5,
                               "target_cluster": 1})


# -- config ---------------------------------------------------------------

@pytest.mark.parametrize("value", [1, [0, 2], "random"])
def test_valid_target_core_forms(value):
    validate_config(_cfg(num_cores=4, target_core=value,
                         injection_mode="breakpoint"))


@pytest.mark.parametrize("value, match", [
    ([0, 4], "out of range"), ([1, 1], "twice"), ([], "empty"),
    ("all", "'random'"), ([0, "1"], "non-negative"), (True, "non-negative"),
])
def test_invalid_target_core_forms(value, match):
    with pytest.raises(ConfigValidationError, match=match):
        validate_config(_cfg(num_cores=4, target_core=value,
                             injection_mode="breakpoint"))


# -- the draw -------------------------------------------------------------

class _Campaign:
    def __init__(self, config, target_type="register"):
        self.config = config
        self.prng = PRNG(config["seed"])
        self.logger = logging.getLogger("t")
        self.window_hits = {}
        self._target_type = target_type


def _faultlist(config, target_type="register"):
    c = _Campaign(config, target_type)
    builder = FaultlistBuilder(
        campaign=c,
        select_point=lambda: c.prng.randint(100, 200),
        select_target=lambda: ((target_type, "x10") if target_type == "register"
                               else (target_type, "0x80001000")),
        backend_bit_width_cap=lambda t: None,
    )
    return builder.generate()


def test_random_spreads_injections_over_every_hart():
    faults = _faultlist(_cfg(num_cores=4, num_injections=400))
    counts = Counter(f.target_core for f in faults)
    assert set(counts) == {0, 1, 2, 3}
    assert min(counts.values()) > 60


def test_a_list_draws_only_from_the_list():
    faults = _faultlist(_cfg(num_cores=4, target_core=[1, 3], num_injections=100))
    assert {f.target_core for f in faults} == {1, 3}


def test_a_fixed_hart_keeps_the_prng_stream():
    single = _faultlist(_cfg(num_injections=20))
    fixed = _faultlist(_cfg(num_cores=4, target_core=2, num_injections=20))
    assert [(f.instruction_count, f.bit_position) for f in single] == \
           [(f.instruction_count, f.bit_position) for f in fixed]
    assert {f.target_core for f in single} == {None}
    assert {f.target_core for f in fixed} == {2}


def test_memory_faults_draw_no_hart():
    faults = _faultlist(_cfg(num_cores=4, target_types=["memory"],
                             num_injections=20), target_type="memory")
    assert {f.target_core for f in faults} == {0}


def test_an_undecidable_random_stops_the_campaign(tmp_path):
    spec = _board(tmp_path, "cpu:\n  clusters: 2\n")
    with pytest.raises(CampaignSetupError, match="which harts"):
        _faultlist(_cfg(num_cores=5, target_cluster=1, board_spec=spec))


# -- the drawn hart reaches gdb and the row --------------------------------

def test_faultspec_carries_the_hart():
    f = FaultSpec(0, 100, "register", "x10", 3, target_core=2)
    assert FaultSpec.from_dict(f.to_dict()).target_core == 2
    assert "target_core" not in FaultSpec(0, 100, "register", "x10", 3).to_dict()
    row = {"injection_id": "1", "instruction_count": "100",
           "target_type": "register", "target_name": "x10",
           "bit_position": "3"}
    assert FaultSpec.from_csv_row({**row, "target_core": "3"}).target_core == 3
    assert FaultSpec.from_csv_row({**row, "target_core": ""}).target_core is None


class _Gdb:
    def __init__(self):
        self.calls = []

    def select_hart(self, hart, cluster=0):
        self.calls.append((hart, cluster))


class _Harness:
    campaign_spec = BaseCampaign.campaign_spec   # the campaign View, built from self.config

    def __init__(self, config):
        self.config = config
        self.gdb = _Gdb()
        self.logger = logging.getLogger("t")
        self._last_actual_pc = None
        self._spec_target_core = None


def test_the_drawn_hart_is_selected_and_recorded():
    h = _Harness({"num_cores": 5, "target_cluster": 1, "target_core": [0, 3]})
    h._spec_target_core = 3
    BaseCampaign._select_target_hart(h)
    r = InjectionResult(injection_id=1, instruction_count=0,
                        target_type="register", target_name="x10",
                        original_value=0, faulty_value=8, bit_position=3)
    BaseCampaign._stamp_target_core(h, r)
    assert h.gdb.calls == [(3, 1)]
    assert r.target_core == 3 and r.target_cluster == 1
    assert h._spec_target_core is None


# -- memory_per_core ------------------------------------------------------------

def _memory_faultlist(config, lo=0x8001d800, size=0x2000):
    c = _Campaign(config, "memory")
    c._memory_start, c._memory_end = lo, lo + size
    builder = FaultlistBuilder(
        campaign=c,
        select_point=lambda: c.prng.randint(100, 200),
        select_target=lambda: ("memory", f"0x{lo + c.prng.randint(0, size - 1):x}"),
        backend_bit_width_cap=lambda t: None,
    )
    return builder.generate()


def test_memory_per_core_lands_in_the_drawn_harts_slice():
    lo, size = 0x8001d800, 0x2000          # z_interrupt_stacks: 4 x 2048 B
    faults = _memory_faultlist(_cfg(num_cores=4, target_types=["memory"],
                                    memory_per_core=True, num_injections=200), lo, size)
    assert {f.target_core for f in faults} == {0, 1, 2, 3}
    for f in faults:
        addr = int(f.target_name, 16)
        assert lo + f.target_core * 2048 <= addr < lo + (f.target_core + 1) * 2048


def test_memory_per_core_with_a_list_keeps_the_slice_count():
    lo = 0x8001d800
    faults = _memory_faultlist(_cfg(num_cores=4, target_types=["memory"], memory_per_core=True,
                                    target_core=[2], num_injections=20), lo)
    for f in faults:
        assert lo + 2 * 2048 <= int(f.target_name, 16) < lo + 3 * 2048


def test_memory_per_core_refuses_an_uneven_target():
    with pytest.raises(CampaignSetupError, match="equal slices"):
        _memory_faultlist(_cfg(num_cores=4, target_types=["memory"], memory_per_core=True),
                          size=0x2001)


def test_memory_per_core_config_checks():
    memory = _cfg(target_types=["memory"], memory_start=".bss", memory_end=".bss",
                  memory_per_core=True)
    del memory["target_registers"]
    with pytest.raises(ConfigValidationError, match="num_cores > 1"):
        validate_config(memory)
    validate_config({**memory, "num_cores": 4, "injection_mode": "breakpoint"})
    with pytest.raises(ConfigValidationError, match="memory faults"):
        validate_config(_cfg(num_cores=4, memory_per_core=True, injection_mode="breakpoint"))


def _polarfire_board(tmp_path):
    return _board(tmp_path, POLARFIRE)


def _mapped_faultlist(tmp_path, cpu_harts, **kw):
    lo, size = 0x8001d800, 0x2000
    config = _cfg(num_cores=5, target_cluster=1, target_types=["memory"], memory_per_core=True,
                  board_spec=_polarfire_board(tmp_path), num_injections=120, **kw)
    c = _Campaign(config, "memory")
    c._memory_start, c._memory_end = lo, lo + size
    c.cpu_harts = cpu_harts
    builder = FaultlistBuilder(
        campaign=c,
        select_point=lambda: c.prng.randint(100, 200),
        select_target=lambda: ("memory", f"0x{lo + c.prng.randint(0, size - 1):x}"),
        backend_bit_width_cap=lambda t: None,
    )
    return builder.generate(), lo


def test_the_cpu_to_hart_map_picks_the_slice(tmp_path):
    # Zephyr booted on U54_3 (hart 3): its CPU 0 is hart 3, then 1, 2, 4.
    faults, lo = _mapped_faultlist(tmp_path, [3, 1, 2, 4])
    hart_of_core = {0: 1, 1: 2, 2: 3, 3: 4}           # board.yaml, cluster 1
    cpu_of_hart = {3: 0, 1: 1, 2: 2, 4: 3}
    for f in faults:
        cpu = cpu_of_hart[hart_of_core[f.target_core]]
        assert lo + cpu * 2048 <= int(f.target_name, 16) < lo + (cpu + 1) * 2048


def test_the_identity_map_matches_the_default(tmp_path):
    mapped, _ = _mapped_faultlist(tmp_path, [1, 2, 3, 4])
    unmapped, _ = _mapped_faultlist(tmp_path, None)
    assert [f.target_name for f in mapped] == [f.target_name for f in unmapped]


def test_a_hart_the_program_does_not_run_on_stops_the_campaign(tmp_path):
    with pytest.raises(CampaignSetupError, match="runs none of the program's CPUs"):
        _mapped_faultlist(tmp_path, [1, 2, 3, 7])


# -- target_core: arriving --------------------------------------------------

@pytest.mark.parametrize("over, match", [
    ({"injection_mode": "icount"}, "state injection_mode: breakpoint"),
    ({"num_cores": 1}, "needs num_cores above 1"),
    ({"simulator_backend": "gem5"}, "the gem5 backend does not say which hart arrived"),
    ({"simulator_backend": "ovp", "simulator": "hfim-sim-ovp@1.0.0", "hang_icount_factor": 3},
     "the ovp backend does not say which hart arrived"),
    ({"simulator_backend": "hardware"}, "the hardware backend does not say which hart arrived"),
    ({"target_types": ["memory"], "target_registers": None, "target_variable": "buf"},
     "a register campaign only"),
])
def test_arriving_is_refused_where_no_hart_arrives(over, match):
    cfg = _cfg(num_cores=4, target_core="arriving", injection_mode="breakpoint")
    cfg.update(over)
    cfg = {k: v for k, v in cfg.items() if v is not None}
    with pytest.raises(ConfigValidationError, match="target_core: arriving: .*" + match):
        validate_config(cfg)


def test_arriving_is_accepted_on_qemu_with_a_breakpoint():
    validate_config(_cfg(num_cores=4, target_core="arriving", injection_mode="breakpoint"))
    assert board.core_candidates({"num_cores": 4, "target_core": "arriving"}) == [0, 1, 2, 3]


def test_arriving_draws_no_hart():
    single = _faultlist(_cfg(num_injections=20, injection_mode="breakpoint"))
    arriving = _faultlist(_cfg(num_cores=4, target_core="arriving", num_injections=20,
                               injection_mode="breakpoint"))
    assert [(f.instruction_count, f.bit_position, f.hit_instance) for f in single] == \
           [(f.instruction_count, f.bit_position, f.hit_instance) for f in arriving]
    assert {f.target_core for f in arriving} == {None}


class _Threads(_Gdb):
    """GDB on QEMU's multiprocess gdbstub: the E51 (process 1) and four
    U54 (process 2), `pcs` the U54s' pcs, `current` the stopped one."""

    def __init__(self, pcs, current):
        super().__init__()
        self.table = [{"id": "1", "target_id": "Thread 1.1 (sifive-e51-riscv-cpu harts[0])",
                       "pc": 0x1000, "current": False}]
        self.table += [{"id": str(k + 2), "target_id": f"Thread 2.{k + 2} (harts[{k}])",
                        "pc": pc, "current": k == current} for k, pc in enumerate(pcs)]
        self.pc = None

    def thread_table(self):
        return self.table

    def select_hart(self, hart, cluster=0):
        super().select_hart(hart, cluster)
        self.pc = self.table[hart + 1]["pc"]


def _arriving_harness(pcs, current, stop=0x800002b4):
    h = _Harness({"seed": 1234, "num_cores": 5, "target_cluster": 1, "target_core": "arriving",
                  "injection_mode": "breakpoint"})
    h.gdb = _Threads(pcs, current)
    h._last_actual_pc = stop
    return h


def test_arriving_selects_the_hart_that_stopped_at_the_point():
    h = _arriving_harness([0x80000020, 0x800002b4, 0x80001234, 0x800002b4], current=3)
    BaseCampaign._record_arrival(h)
    assert h._last_arrival == (3, "1;3")
    BaseCampaign._select_target_hart(h)
    assert h.gdb.calls == [(3, 1)] and h._spec_target_core == 3
    h._last_target_pc = h.gdb.pc
    BaseCampaign._check_arriving_pc(h)
    r = InjectionResult(injection_id=1, instruction_count=0x800002b4, target_type="register",
                        target_name="x10", original_value=0, faulty_value=8, bit_position=3)
    BaseCampaign._stamp_target_core(h, r)
    assert (r.target_core, r.arrival_core, r.harts_at_pc) == (3, 3, "1;3")


@pytest.mark.parametrize("injection_id, hart", [(1, 0), (4, 2)])
def test_two_harts_at_the_point_and_the_stopped_one_elsewhere_take_the_drawn_one(
        injection_id, hart):
    # GDB stopped on a hart that is not at the point: one of the two at it,
    # drawn from (seed, injection_id) (seed 1234: id 1 draws the first,
    # id 4 the second).
    h = _arriving_harness([0x800002b4, 0x80001234, 0x800002b4, 0x80000020], current=1)
    h._row_injection_id = injection_id
    BaseCampaign._record_arrival(h)
    assert h._last_arrival == (hart, "0;2")
    BaseCampaign._select_target_hart(h)
    assert h.gdb.calls == [(hart, 1)]


def test_arriving_injects_nothing_when_no_hart_is_at_the_point():
    h = _arriving_harness([0x80000020, 0x80001234, 0x80001238, 0x80000024], current=0)
    BaseCampaign._record_arrival(h)
    assert h._last_arrival is None
    with pytest.raises(Exception, match="GDB shows no hart of target_cluster 1 at the point"):
        BaseCampaign._select_target_hart(h)
    assert h.gdb.calls == []


def test_arriving_refuses_a_selected_hart_away_from_the_point():
    h = _arriving_harness([0x800002b4, 0x80001234, 0x800002b4, 0x80000020], current=0)
    BaseCampaign._record_arrival(h)
    BaseCampaign._select_target_hart(h)
    h._last_target_pc = 0x80001234      # GDB moved on: not the point
    with pytest.raises(Exception, match="is at 0x80001234, not at the point 0x800002b4"):
        BaseCampaign._check_arriving_pc(h)
