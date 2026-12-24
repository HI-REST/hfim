# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The 1.26.0 arrival columns only where a campaign asks for them, the GDB
thread query a late answer cannot shift, and the QEMU target_core: arriving
wiring (record, select, read the pc, check), each broken on purpose by a
test here when it fails."""
import json
import logging
from pathlib import Path

import pytest

from fim.campaigns.arrivals import reports_arrivals
from fim.campaigns.base_campaign import (BaseCampaign, CampaignExecutionError, FaultSpec,
                                         InjectionResult)
from fim.core.gdb_controller import GDBController, GDBError
from tests.tools.breakpoint_outputs import outputs

FIX = Path(__file__).parent / "fixtures" / "qemu-1.25.1" / "breakpoint_outputs.json"
POINT = 0x800002b4


# -- H1: an existing campaign writes the files of 1.25.x ---------------------

def test_a_symbol_campaign_without_the_new_keys_writes_the_files_of_1_25_1():
    # tests/tools/breakpoint_outputs.py on fbfa426 (v1.25.1) gave the fixture:
    # faultlist.json entries, injections.csv and report.tsv columns, on one
    # hart and on four, of a QEMU breakpoint campaign with inject_at_symbol.
    assert outputs() == json.loads(FIX.read_text())


def test_arriving_opts_into_the_arrival_columns():
    got = outputs({"target_core": "arriving"})["cores4"]
    assert {"arrival_core", "harts_at_pc", "inject_symbol"} <= set(got["injections_columns"])
    assert got["report_columns"][-2:] == ["arrival_core", "harts_at_pc"]
    assert all(f["inject_symbol"] == "work_step" for f in got["faultlist"])


def test_who_opts_in(tmp_path):
    csv = tmp_path / "list.csv"
    csv.write_text("injection_id,inject_symbol,instruction_count,target_type,target_name,"
                   "bit_position\n1,test_thread,,register,x1,3\n")
    plain = tmp_path / "plain.csv"
    plain.write_text("injection_id,instruction_count,target_type,target_name,bit_position\n")
    assert reports_arrivals({"num_cores": 4, "target_core": "arriving"})
    assert reports_arrivals({"simulator_backend": "rtl", "num_cores": 4})
    assert reports_arrivals({"num_cores": 4, "faultlist_csv": str(csv)})
    assert not reports_arrivals({"num_cores": 4, "faultlist_csv": str(plain)})
    assert not reports_arrivals({"num_cores": 4, "injection_mode": "breakpoint",
                                 "inject_at_symbol": "work_step"})
    assert not reports_arrivals({"simulator_backend": "rtl"})


# -- M1: the thread query, matched by its MI token ---------------------------

class _MI:
    """pygdbmi as GDBController reads it. `answers` maps the n-th
    -thread-info (1-based) to the reads after which its result arrives (None:
    never); a stale result of another token can arrive first."""

    def __init__(self, answers, stale=False):
        self.answers, self.stale, self.queue, self.sent = answers, stale, [], []

    def write(self, command, timeout_sec=0, raise_error_on_timeout=False):
        self.sent.append(command)
        token = int(command.split("-", 1)[0])
        delay = self.answers.get(len(self.sent))
        if self.stale:
            self.queue.append([0, {"type": "result", "token": token - 1, "message": "done",
                                   "payload": {"value": "0x1234"}}])
        if delay is not None:
            self.queue.append([delay, {"type": "result", "token": token, "message": "done",
                                       "payload": {"current-thread-id": "3", "threads": [
                                           {"id": "2", "target-id": "Thread 2.2 (harts[0])",
                                            "frame": {"addr": "0x800002b4"}},
                                           {"id": "3", "target-id": "Thread 2.3 (harts[1])",
                                            "frame": {"addr": "0x800002b4"}}]}}])
        return []

    def get_gdb_response(self, timeout_sec=0, raise_error_on_timeout=False):
        out = []
        for item in self.queue:
            item[0] -= 1
            if item[0] < 0:
                out.append(item[1])
        self.queue = [i for i in self.queue if i[0] >= 0]
        return out


def _gdb(mi):
    g = GDBController(gdb_binary="/usr/bin/gdb")
    g._gdbmi, g._connected = mi, True
    return g


def test_a_late_answer_is_waited_for_and_is_this_querys():
    # The answer comes after the first wait (0.02 s reads): the drain takes
    # it, and the stale result of another token is not taken for it.
    mi = _MI({1: 30}, stale=True)
    table = _gdb(mi).thread_table(timeout=0.3)
    assert [(t["id"], t["pc"], t["current"]) for t in table] == \
        [("2", POINT, False), ("3", POINT, True)]
    assert len(mi.sent) == 1


def test_an_unanswered_query_is_asked_again_with_a_new_token():
    mi = _MI({2: 0})
    assert len(_gdb(mi).thread_table(timeout=0.05)) == 2
    assert [c.split("-", 1)[1] for c in mi.sent] == ["thread-info", "thread-info"]
    assert len({c.split("-", 1)[0] for c in mi.sent}) == 2


def test_no_answer_at_all_fails_the_injection():
    with pytest.raises(GDBError, match="-thread-info: no answer to token"):
        _gdb(_MI({})).thread_table(attempts=2, timeout=0.05)


# -- M2 and L1: the QEMU arriving wiring ---------------------------------------

class _Gdb:
    """GDB at a stop on the PolarFire: the E51 (process 1) and four U54
    (process 2); `pcs` the U54s' pcs and `current` the stopped thread."""

    def __init__(self, pcs, current, moved=None):
        self.table = [{"id": "1", "target_id": "Thread 1.1 (harts[0])", "pc": 0x1000,
                       "current": False}]
        self.table += [{"id": str(k + 2), "target_id": f"Thread 2.{k + 2} (harts[{k}])",
                        "pc": pc, "current": k == current} for k, pc in enumerate(pcs)]
        self.selected, self.moved, self.writes = None, moved, []

    def thread_table(self):
        return self.table

    def select_hart(self, hart, cluster=0):
        self.selected = (hart, cluster)

    def get_pc(self):
        if self.moved is not None:
            return self.moved
        return self.table[self.selected[0] + 1]["pc"]

    def read_register(self, name):
        return 0x10

    def write_register(self, name, value):
        self.writes.append((self.selected, name, value))


def _campaign(gdb, pause=False):
    from fim.campaigns.register_campaign import RegisterCampaign
    c = RegisterCampaign.__new__(RegisterCampaign)
    c.config = {"seed": 1234, "num_cores": 5, "target_cluster": 1, "target_core": "arriving",
                "injection_mode": "breakpoint", "fault_model": "single_bit_flip",
                "target_types": ["register"], "target_registers": ["x10"]}
    c.logger = logging.getLogger("t")
    c.gdb, c._last_actual_pc, c._spec_target_core = gdb, POINT, None
    c._stop_by_pause = pause
    return c


def _inject(c):
    from fim.core.fault_models import SingleBitFlip
    from fim.utils.prng import SeededPRNG
    return c.inject_fault("x10", SingleBitFlip(prng=SeededPRNG(1)), bit_position=3)


def test_arriving_writes_the_hart_that_stopped_at_the_point():
    # Two U54 at the point; GDB stopped on hart 3 (thread 2.5).
    g = _Gdb([POINT, 0x80001234, 0x80000020, POINT], current=3)
    c = _campaign(g)
    assert _inject(c) == (0x10, 0x18, 3)
    assert g.writes == [((3, 1), "x10", 0x18)]
    assert c._spec_target_core == 3 and c._last_target_pc == POINT
    r = InjectionResult(1, POINT, "register", "x10", 0x10, 0x18, 3)
    BaseCampaign._stamp_target_core(c, r)
    assert (r.target_core, r.arrival_core, r.harts_at_pc, r.target_pc) == (3, 3, "0;3", POINT)


def test_arriving_writes_nothing_when_the_selected_hart_has_moved_off_the_point():
    g = _Gdb([POINT, 0x80001234, 0x80000020, POINT], current=0, moved=0x80001234)
    with pytest.raises(CampaignExecutionError, match="is at 0x80001234, not at the point"):
        _inject(_campaign(g))
    assert g.writes == []


def test_arriving_writes_nothing_without_a_hart_at_the_point():
    g = _Gdb([0x80000020, 0x80001234, 0x80001238, 0x80000024], current=0)
    with pytest.raises(CampaignExecutionError, match="GDB shows no hart of target_cluster 1"):
        _inject(_campaign(g))
    assert g.writes == []


def test_after_the_plugins_pause_gdbs_current_thread_does_not_choose():
    # After a QMP pause GDB's current thread is QEMU's choice: with one hart
    # at the point it is that hart, whatever GDB's current thread is.
    one = _Gdb([0x80001234, POINT, 0x80000020, 0x80000024], current=3)
    c = _campaign(one, pause=True)
    _inject(c)
    assert one.writes[0][0] == (1, 1)


@pytest.mark.parametrize("injection_id, hart", [(1, 1), (4, 3)])
def test_after_the_pause_two_harts_at_the_point_inject_the_drawn_one(injection_id, hart):
    # Harts 1 and 3 at the point, GDB's current thread on hart 3: the hart
    # drawn from (seed, injection_id) is injected (seed 1234: id 1 draws the
    # first, id 4 the second), recorded as target_core, and harts_at_pc
    # names both.
    two = _Gdb([0x80000020, POINT, 0x80001234, POINT], current=3)
    c = _campaign(two, pause=True)
    c._row_injection_id = injection_id
    _inject(c)
    assert two.writes[0][0] == (hart, 1) and c._last_target_pc == POINT
    r = InjectionResult(injection_id, POINT, "register", "x10", 0x10, 0x18, 3)
    BaseCampaign._stamp_target_core(c, r)
    assert (r.target_core, r.arrival_core, r.harts_at_pc) == (hart, hart, "1;3")


def test_a_thread_list_gdb_does_not_give_is_an_infrastructure_failure():
    g = _Gdb([POINT, 0, 0, 0], current=0)
    g.thread_table = lambda: (_ for _ in ()).throw(GDBError("-thread-info: no answer"))
    with pytest.raises(CampaignExecutionError, match="infrastructure failure: GDB gave no "
                                                     "thread list at the stop"):
        _inject(_campaign(g))


def test_the_thread_table_finds_the_current_thread():
    mi = _MI({1: 0})
    table = _gdb(mi).thread_table(timeout=0.1)
    assert [t["current"] for t in table] == [False, True]
    c = _campaign(None)
    c.gdb = _gdb(_MI({1: 0}))
    BaseCampaign._record_arrival(c)
    # Thread 2.3 is harts[1], the current one, at the point with 2.2.
    assert c._last_arrival == (1, "0;1")


# -- L2: an RTL breakpoint replay row still means its instant -------------------

def test_an_rtl_replay_row_of_another_golden_is_refused():
    from fim.core import rtl_plan
    targets = [rtl_plan.Target(f"t{n}", 64, arch_reg=f"x{n}", core=0) for n in range(1, 32)]
    arrivals = rtl_plan.Arrivals(POINT, ((1200, 0), (1800, 1), (1800, 3)), "test_thread")
    row = FaultSpec.from_csv_row({"injection_id": "1", "instruction_count": str(POINT),
                                  "target_type": "register", "target_name": "x1",
                                  "bit_position": "3", "hit_instance": "1", "target_core": "0",
                                  "cycle": "1800", "arrival_core": "1"})
    assert rtl_plan.check_replay([row], targets, 6000, rtl_plan.REGISTER, design_cores=4,
                                 arrivals=arrivals) == []
    row.recorded_cycle = 1900
    problems = rtl_plan.check_replay([row], targets, 6000, rtl_plan.REGISTER, design_cores=4,
                                     arrivals=arrivals)
    assert problems and "this golden's arrival 1 is cycle 1800, core 1: another golden" in problems[0]
    assert "recorded_cycle" not in row.to_dict() and "cycle" not in row.to_dict()


def test_a_qemu_row_with_an_arrival_core_and_no_cycle_names_the_other_backend():
    # An injections.csv of a QEMU arriving campaign: arrival_core, no cycle.
    from fim.core import rtl_plan
    targets = [rtl_plan.Target(f"t{n}", 64, arch_reg=f"x{n}", core=0) for n in range(1, 32)]
    arrivals = rtl_plan.Arrivals(POINT, ((1200, 0), (1800, 1), (1800, 3)), "test_thread")
    row = FaultSpec.from_csv_row({"injection_id": "1", "instruction_count": str(POINT),
                                  "target_type": "register", "target_name": "x1",
                                  "bit_position": "3", "hit_instance": "1", "target_core": "0",
                                  "arrival_core": "0"})
    problems = rtl_plan.check_replay([row], targets, 6000, rtl_plan.REGISTER, design_cores=4,
                                     arrivals=arrivals)
    assert len(problems) == 1
    assert "records arrival_core 0 and no cycle: the list comes from another backend" in problems[0]
    assert "Leave arrival_core blank to run" in problems[0]
    assert "cycle None" not in problems[0] and "another golden" not in problems[0]
    # With target_core: arriving the row's target_core is its arrival's too.
    problems = rtl_plan.check_replay([row], targets, 6000, rtl_plan.REGISTER, design_cores=4,
                                     arrivals=arrivals, arriving=True)
    assert "Leave arrival_core blank (and target_core, which target_core: arriving" in problems[0]


# -- L7: one golden for one point ---------------------------------------------------

def test_the_point_in_the_golden_key_is_a_number():
    from fim.core.artifacts.adapters.simulator import point_number
    assert point_number(4) == point_number("4") == point_number("0x4") == 4
    assert point_number(None) is None and point_number("") is None


# -- 029: a replayed row's miss says it is a replay -----------------------------

def _firmware_miss(tmp_path, replay):
    """A breakpoint fault on a firmware boot whose hit is not reached after
    the plugin fired for it: with faultlist_csv the row was pinned from the
    start, without it the plugin's firing pinned it."""
    from fim.campaigns.register_campaign import RegisterCampaign
    c = RegisterCampaign.__new__(RegisterCampaign)
    c.config = {"seed": 1, "num_cores": 1, "injection_mode": "breakpoint",
                "fault_model": "single_bit_flip", "target_types": ["register"],
                "target_registers": ["x10"], "firmware_path": str(tmp_path / "hss.elf")}
    if replay:
        c.config["faultlist_csv"] = str(tmp_path / "f.csv")
    c.logger = logging.getLogger("t")
    c.lifecycle = c.prng = None
    for name in ("_start_qemu_for_injection", "_connect_gdb_for_injection",
                 "_restore_checkpoint", "_cleanup_injection", "_record_off_target"):
        setattr(c, name, lambda *a, **k: None)
    c._witness_fired = lambda: True

    def run(pc, k):
        c._pc_trigger_path = "plugin"
        raise CampaignExecutionError("program exited without hitting breakpoint")
    c._execute_to_injection_point = run
    c._select_injection_address = lambda: pytest.fail("the fault was redrawn")
    spec = FaultSpec(index=0, instruction_count=0x80000100, target_type="register",
                     target_name="x10", bit_position=3, hit_instance=2)
    with pytest.raises(CampaignExecutionError) as e:
        c._run_single_injection_from_spec(spec)
    return str(e.value)


def test_a_replayed_rows_miss_names_the_replay(tmp_path):
    text = _firmware_miss(tmp_path, replay=True)
    assert "hit 2 of 0x80000100 was not reached in this run; a replayed row of " \
           "faultlist_csv is pinned" in text and "not redrawn" in text
    assert "plugin fired" not in text


def test_a_drawn_rows_miss_after_the_plugin_fired_says_so(tmp_path):
    text = _firmware_miss(tmp_path, replay=False)
    assert "was not reached after the plugin fired for it or its stop was refused" in text
