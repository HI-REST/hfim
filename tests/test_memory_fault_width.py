# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One width rule for a memory fault, on every backend.

A memory fault is an address, a width of memory_access_size bytes and the
distinct bit positions inside that width. The fault list draws only those
bits, a replay accepts exactly those bits, every backend writes exactly
those bytes, and a write whose result is not that fault is an
infrastructure failure, never a masked run.

Offline: gem5 and the board are never started; the gem5 command line is
captured and its injection report is written by the test.
"""

import csv
import json
import os
import warnings
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec
from fim.campaigns.memory_campaign import MemoryCampaign
from fim.core.gem5_controller import GEM5Controller
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.utils.prng import SeededPRNG


def _memory_campaign(tmp_path, backend="qemu", **extra):
    settings = dict(benchmark="example", simulator_backend=backend, seed=7,
                    num_injections=40, timeout=5, fault_target="memory",
                    fault_model="single_bit_flip", memory_start=4096,
                    memory_end=8192, memory_access_size=1,
                    injection_mode="timer", max_instructions=100)
    settings.update(extra)
    path = tmp_path / f"campaign-{len(list(tmp_path.iterdir()))}.yaml"
    path.write_text(yaml.safe_dump(settings))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        campaign = MemoryCampaign(str(path))
    campaign.prng = SeededPRNG(seed=settings["seed"])
    campaign.fim_init_icount, campaign.total_instructions = 10, 100
    if not campaign.fault_plan.memory_random_fallback:
        campaign._memory_start, campaign._memory_end = campaign._validate_memory_range()
    return campaign


def _gem5_cmdline(tmp_path, spec):
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config="/tmp/fim_inject.py",
                                memory_size="256MB", timeout_seconds=60)
    captured = {}

    def capture(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        captured["args"] = list(extra_args)
        return (type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(), False, 0.1)

    with patch.object(GEM5Controller, "_run_subprocess", capture):
        try:
            controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                     fault_spec=spec, output_dir=str(tmp_path))
        except Exception:
            pass  # only the command line matters here
    return captured["args"]


def _gem5_sim(config):
    sim = Gem5SimulatorController()
    sim._config = config
    return sim


def _report_of(pending, original, faulty, **over):
    """The injection_report.json gem5 writes for `pending` (hfim-sim-gem5
    23.4.0: it names the target and the fault_size it wrote)."""
    target = pending.target_name or "0x1000"
    report = {
        "fault_type": "memory", "target": f"mem[0x{int(target, 0):016x}]",
        "fault_mask": f"0x{pending.fault_mask:016x}", "mask_source": "explicit",
        "original_value": f"0x{original:016x}", "faulty_value": f"0x{faulty:016x}",
        "instruction_count": pending.instruction_count,
        "fault_size": pending.fault_size,
    }
    report.update(over)
    return report


def _report(tmp_path, pending, original, faulty, **over):
    """The integrity verdict (#32's report_rejection) on that report."""
    from fim.core.injection_integrity import report_rejection
    return report_rejection(pending, _report_of(pending, original, faulty, **over))


def _bits(fault):
    return fault.bit_positions or [fault.bit_position]


# -- A63-30: a stated bit_width does not widen a memory fault ----------------

@pytest.mark.parametrize("backend", ["qemu", "gem5", "hardware"])
@pytest.mark.parametrize("size", [1, 4])
def test_a_wide_bit_width_is_refused_not_drawn(tmp_path, backend, size):
    # A stated bit_width cannot widen a memory fault past its access: the
    # campaign stops at load, it never draws (or records) such a width.
    with pytest.raises(CampaignSetupError, match="wider than a memory fault"):
        _memory_campaign(tmp_path, backend, bit_width=64, memory_access_size=size)


def test_a_narrower_bit_width_still_narrows_the_memory_draw(tmp_path):
    campaign = _memory_campaign(tmp_path, bit_width=8, memory_access_size=4)
    assert max(b for f in campaign.build_faultlist() for b in _bits(f)) < 8


def test_gem5_is_told_the_bytes_a_memory_fault_writes(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 3, size=1, instruction_count=100)
    assert "--fault-size=1" in _gem5_cmdline(tmp_path, sim._pending_fault)


def test_gem5_refuses_a_mask_wider_than_the_access(stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    with pytest.raises(ValueError, match="outside"):
        sim.inject_memory_fault(0x1000, 1 << 50, size=1, instruction_count=100)


def test_a_gem5_write_outside_the_access_is_an_infrastructure_failure(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 3, size=1, instruction_count=100)
    pending = sim._pending_fault
    # The report says gem5 changed byte 6 of the word, not the declared byte.
    message = _report(tmp_path, pending, 0, (1 << 3) | (1 << 50))
    assert message and message.startswith("infrastructure failure"), message
    assert _report(tmp_path, pending, 0, 1 << 3) is None


def test_the_loader_says_what_a_wide_bit_width_does(tmp_path):
    from fim.utils.config import ConfigValidationError, load_config
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict(
        benchmark="example", seed=7, num_injections=5, timeout=5,
        fault_target="memory", fault_model="single_bit_flip",
        memory_start=4096, memory_end=8192, memory_access_size=4, bit_width=64)))
    with pytest.raises(ConfigValidationError) as e:
        load_config(str(path))
    assert "0-31" in str(e.value) and "memory_access_size" in str(e.value), e.value


def test_no_warning_when_bit_width_fits_the_access(tmp_path):
    from fim.utils.config import load_config
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict(
        benchmark="example", seed=7, num_injections=5, timeout=5,
        fault_target="memory", fault_model="single_bit_flip",
        memory_start=4096, memory_end=8192, memory_access_size=8, bit_width=64)))
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        load_config(str(path))
    assert not [w for w in seen if "bit_width" in str(w.message)]


# -- A63-28: the random-DRAM fallback writes the access, and a no-op fails ---

def test_the_random_fallback_is_told_the_access_size(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5",
                     "memory_random_fallback": True})
    sim.inject_memory_fault(0, 1 << 9, size=4, instruction_count=100,
                            random_fallback=True)
    args = _gem5_cmdline(tmp_path, sim._pending_fault)
    assert "--fault-size=4" in args and "--fault-target=" in args, args


def test_a_flip_that_changed_no_bit_is_an_infrastructure_failure(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0, 1 << 9, size=4, instruction_count=100,
                            random_fallback=True)
    message = _report(tmp_path, sim._pending_fault, 0, 0)
    assert message and message.startswith("infrastructure failure"), message
    assert _report(tmp_path, sim._pending_fault, 0, 1 << 9) is None


def test_a_stuck_at_that_finds_the_bit_already_stuck_is_a_fault(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5",
                     "fault_model": "stuck_at_1"})
    sim.inject_memory_fault(0x1000, 1 << 9, size=4, instruction_count=100)
    assert _report(tmp_path, sim._pending_fault, 1 << 9, 1 << 9) is None
    assert _report(tmp_path, sim._pending_fault, 0, 0)


def _run_with_exit(tmp_path, pending, report, returncode, workers=1):
    """One gem5 run through the real GEM5Controller.run_injection (the
    sequential loop and every parallel worker call it): the stand-in
    subprocess writes stats.txt and `report`, then exits `returncode`."""
    from fim.campaigns import gem5_parallel_runner as runner

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        (Path(outdir) / "stats.txt").write_text("simInsts 100\n")
        (Path(outdir) / "injection_report.json").write_text(json.dumps(report))
        return (type("R", (), {"returncode": returncode, "stdout": "",
                               "stderr": "Segmentation fault"})(), False, 0.1)

    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config="/tmp/fim_inject.py",
                                memory_size="256MB", timeout_seconds=60)
    out = tmp_path / f"injection-{workers}-{returncode}"
    out.mkdir()
    with patch.object(GEM5Controller, "_run_subprocess", fake):
        if workers == 1:
            return controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                            fault_spec=pending, output_dir=str(out))
        spec = runner.WorkerSpec(injection_id=1, fault_spec=pending, benchmark_elf="/tmp/elf",
                                 checkpoint_dir="", output_dir=str(out), timeout=5,
                                 state_dump=False, observable_vars=None, fim_init_addr=0,
                                 fim_exit_addr=0, launch=None)
        with patch.object(runner, "controller_for", lambda spec: controller):
            return runner._run_one(spec).run


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("returncode", [0, -11, 139])
def test_a_no_op_write_is_rejected_even_under_teardown_noise(tmp_path, stub_gem5_binary,
                                                             workers, returncode):
    # CORE-3: gem5 v23 exits -11/139 after every successful run; that
    # diagnostic must not hide the write check. The verdict rides on
    # InjectionRun.rejected (#32), the one integrity path.
    from fim.core.injection_integrity import is_rejection
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 9, size=4, instruction_count=100)
    pending = sim._pending_fault
    run = _run_with_exit(tmp_path, pending, _report_of(pending, 0, 0), returncode, workers)
    assert run.rejected and "bit(s) [9]" in run.rejected, run
    assert is_rejection(run.error_message), run.error_message
    ok = _run_with_exit(tmp_path, pending, _report_of(pending, 0, 1 << 9), returncode,
                        workers + 10)
    assert ok.rejected is None


def test_a_classified_rejected_row_is_an_infrastructure_failure(tmp_path, stub_gem5_binary):
    from fim.analysis.classifier import OutcomeClassifier
    from fim.campaigns.base_campaign import InjectionResult
    from fim.core.injection_integrity import settle
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 9, size=4, instruction_count=100)
    run = _run_with_exit(tmp_path, sim._pending_fault,
                         _report_of(sim._pending_fault, 0, 0), -11)
    row = InjectionResult(injection_id=1, instruction_count=100, target_type="memory",
                          target_name="0x1000", original_value=0, faulty_value=0,
                          bit_position=9)
    row.uart_output, row.exit_code, row.execution_time = "OK", -11, 0.1
    row.error_message, row.completed, row.crashed = run.error_message, True, False
    settle(row, run.rejected)
    OutcomeClassifier(golden_output="OK").classify_batch([row])
    assert row.outcome == "infrastructure_failure"


# -- A63-17: a generated gem5 memory faultlist replays -----------------------

def _write_faultlist(path, faults):
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "injection_id", "instruction_count", "target_type", "target_name",
            "bit_position", "bit_positions", "hit_instance", "target_core"])
        writer.writeheader()
        for f in faults:
            writer.writerow({
                "injection_id": f.index + 1, "instruction_count": f.instruction_count,
                "target_type": f.target_type, "target_name": f.target_name,
                "bit_position": f.bit_position,
                "bit_positions": ";".join(map(str, f.bit_positions or [])),
                "hit_instance": f.hit_instance,
                "target_core": "" if f.target_core is None else f.target_core})


@pytest.mark.parametrize("multi", [1, 3])
def test_a_generated_gem5_memory_faultlist_replays(tmp_path, multi):
    drawn = _memory_campaign(tmp_path, "gem5", memory_access_size=4,
                             num_injections=8, multi_bit_count=multi).build_faultlist()
    assert max(b for f in drawn for b in _bits(f)) >= 8   # the case that was refused
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, drawn)
    replayed = _memory_campaign(tmp_path, "gem5", memory_access_size=4, num_injections=8,
                                multi_bit_count=multi,
                                faultlist_csv=str(csv_path)).build_faultlist()
    assert [f.to_dict() for f in replayed] == [f.to_dict() for f in drawn]


def test_a_replayed_bit_outside_the_access_is_refused_on_every_backend(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1000", 9)])
    for backend in ("qemu", "gem5"):
        with pytest.raises(CampaignSetupError, match=r"outside the 1-byte access"):
            _memory_campaign(tmp_path, backend, faultlist_csv=str(csv_path),
                             num_injections=1).build_faultlist()


# -- A63-40: a per-core slice holds whole accesses ---------------------------

def test_per_core_slices_of_an_unaligned_object_are_refused(tmp_path):
    campaign = _memory_campaign(tmp_path, memory_start=4097, memory_end=4113,
                                memory_access_size=4, num_cores=2, target_core=[0, 1],
                                memory_per_core=True, num_injections=60)
    with pytest.raises(CampaignSetupError, match="aligned"):
        campaign.build_faultlist()


def test_per_core_faults_of_an_aligned_object_stay_in_their_slice(tmp_path):
    campaign = _memory_campaign(tmp_path, memory_start=4096, memory_end=4112,
                                memory_access_size=4, num_cores=2, target_core=[0, 1],
                                memory_per_core=True, num_injections=60)
    for f in campaign.build_faultlist():
        lo = 4096 + 8 * f.target_core
        address = int(f.target_name, 0)
        assert lo <= address and address + 4 <= lo + 8, (f.target_core, hex(address))


# -- A63-16: one fault names each bit once -----------------------------------

def test_a_row_naming_a_bit_twice_is_refused():
    row = {"injection_id": "1", "instruction_count": "50", "target_type": "memory",
           "target_name": "0x1000", "bit_position": "3", "bit_positions": "3;3"}
    with pytest.raises(ValueError, match="more than once"):
        FaultSpec.from_csv_row(row, 8)
    row.update(target_type="register", target_name="a0")
    with pytest.raises(ValueError, match="more than once"):
        FaultSpec.from_csv_row(row, 8)


def test_a_faultlist_naming_a_bit_twice_does_not_load(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1000", 3, bit_positions=[3, 3])])
    with pytest.raises(CampaignSetupError, match="more than once"):
        _memory_campaign(tmp_path, faultlist_csv=str(csv_path),
                         num_injections=1).build_faultlist()


def test_the_qemu_injector_does_not_cancel_a_repeated_bit(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    from fim.core.fault_models import SingleBitFlip

    class Memory:
        data = bytearray(8192)

        def read_memory(self, address, size):
            return bytes(self.data[address:address + size])

        def write_memory(self, address, value, size):
            self.data[address:address + size] = value.to_bytes(size, "little")

    campaign = _memory_campaign(tmp_path)
    campaign.gdb = Memory()
    with pytest.raises(CampaignExecutionError, match="more than once"):
        campaign.inject_fault("0x1000", SingleBitFlip(seed=7), 3, bit_positions=[3, 3])
    with pytest.raises(CampaignExecutionError, match="outside the 1-byte access"):
        campaign.inject_fault("0x1000", SingleBitFlip(seed=7), 9)
    assert not any(campaign.gdb.data)


# -- gem5 packages: --fault-size is in hfim-sim-gem5 FAULT_SIZE_SINCE --------

def _package(tmp_path, version):
    """The hfim-sim-gem5 package of `version`, resolved from its manifest."""
    from fim import __version__
    from fim.core.simulator_manifest import resolve_simulator
    manifest = tmp_path / f"pkg-{version}" / "manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text(yaml.safe_dump({
        "name": "hfim-sim-gem5", "version": version, "core": ">=1.1,<2",
        "backends": ["gem5"],
        "configs": {"golden": "fim_golden.py", "inject": "fim_inject.py"},
        "runtime": {"docker": {"image": f"hfim-sim-gem5:{version}",
                               "binary": {"gem5": "/opt/gem5.opt"}}},
    }))
    return resolve_simulator({"simulator": f"hfim-sim-gem5@{version}",
                              "simulator_manifest": str(manifest), "runtime": "docker"},
                             __version__)


def test_a_gem5_memory_campaign_needs_a_package_that_takes_the_size(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    from fim.campaigns.memory_campaign import FAULT_SIZE_SINCE
    campaign = _memory_campaign(tmp_path, "gem5")
    with pytest.raises(CampaignExecutionError,
                       match=rf"needs hfim-sim-gem5 {FAULT_SIZE_SINCE} or newer"):
        campaign._check_simulator(_package(tmp_path, "23.2.0"))
    campaign._check_simulator(_package(tmp_path, FAULT_SIZE_SINCE))
    campaign._check_simulator(None)   # explicit gem5 paths name no version


# == Round 2 =================================================================

# -- CORE-1: one address, whatever the CSV spelling and the backend ----------

@pytest.mark.parametrize("spelled", ["4096", "0x1000", "0X1000", " 4096 "])
def test_a_csv_memory_address_has_one_meaning(spelled):
    row = {"injection_id": "1", "instruction_count": "50", "target_type": "memory",
           "target_name": spelled, "bit_position": "9"}
    assert FaultSpec.from_csv_row(row, 32).target_name == "0x1000"


@pytest.mark.parametrize("bad", ["zz", "-4", "0100"])
def test_a_csv_memory_address_that_is_no_address_is_refused(bad):
    row = {"injection_id": "1", "instruction_count": "50", "target_type": "memory",
           "target_name": bad, "bit_position": "1"}
    with pytest.raises(ValueError, match="not an address"):
        FaultSpec.from_csv_row(row, 8)


@pytest.mark.parametrize("backend", ["qemu", "gem5", "hardware"])
def test_a_decimal_replay_address_is_the_same_bytes_on_every_backend(tmp_path, backend):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "4096", 9)])
    fault, = _memory_campaign(tmp_path, backend, memory_access_size=4,
                              faultlist_csv=str(csv_path), num_injections=1).build_faultlist()
    assert fault.target_name == "0x1000"


def test_the_sequential_gem5_and_board_loop_reads_the_address_as_c_does():
    import inspect
    from fim.campaigns import base_campaign
    source = inspect.getsource(base_campaign.BaseCampaign._run_gem5_campaign)
    assert "int(target_name, 16)" not in source


# -- CORE-2: a replayed row writes inside its target and its slice -----------

def test_a_replayed_access_that_runs_past_the_target_is_refused(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1003", 9)])
    for backend in ("qemu", "gem5", "hardware"):
        with pytest.raises(CampaignSetupError, match=r"0x1003-0x1006\) is outside the memory target"):
            _memory_campaign(tmp_path, backend, memory_start=4096, memory_end=4100,
                             memory_access_size=4, faultlist_csv=str(csv_path),
                             num_injections=1).build_faultlist()


def test_a_replayed_row_below_the_target_is_refused(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0xffc", 1)])
    with pytest.raises(CampaignSetupError, match="outside the memory target"):
        _memory_campaign(tmp_path, memory_access_size=4, faultlist_csv=str(csv_path),
                         num_injections=1).build_faultlist()


def _per_core(tmp_path, csv_path, start, end, backend="qemu", rows=1):
    return _memory_campaign(tmp_path, backend, memory_start=start, memory_end=end,
                            memory_access_size=4, num_cores=2, target_core=[0, 1],
                            memory_per_core=True, faultlist_csv=str(csv_path),
                            num_injections=rows)


def test_a_replayed_per_core_row_of_an_unaligned_object_is_refused(tmp_path):
    # The row main drew at seed 7: 0x1010, core 1, object [4097, 4113).
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1010", 11, target_core=1)])
    with pytest.raises(CampaignSetupError, match="aligned"):
        _per_core(tmp_path, csv_path, 4097, 4113).build_faultlist()


def test_a_replayed_per_core_row_in_another_cores_slice_is_refused(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1000", 3, target_core=1)])
    with pytest.raises(CampaignSetupError, match="slice of target_core 1"):
        _per_core(tmp_path, csv_path, 4096, 4112).build_faultlist()
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1008", 3, target_core=1)])
    fault, = _per_core(tmp_path, csv_path, 4096, 4112).build_faultlist()
    assert fault.target_name == "0x1008"        # replayed where it says, never moved


def test_a_generated_per_core_faultlist_replays(tmp_path):
    drawn = _memory_campaign(tmp_path, memory_start=4096, memory_end=4112,
                             memory_access_size=4, num_cores=2, target_core=[0, 1],
                             memory_per_core=True, num_injections=20).build_faultlist()
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, drawn)
    replayed = _per_core(tmp_path, csv_path, 4096, 4112, rows=20)
    assert [f.to_dict() for f in replayed.build_faultlist()] == [f.to_dict() for f in drawn]


# -- CORE-3: the write check survives gem5 teardown noise -----------------------
# (test_a_no_op_write_is_rejected_even_under_teardown_noise, above, drives
# GEM5Controller.run_injection for the sequential loop and a parallel worker.)

def test_an_injector_that_does_not_report_its_size_is_rejected(tmp_path, stub_gem5_binary):
    # An image that predates --fault-size writes no fault_size: its run
    # cannot show it wrote the declared bytes, whatever its version says.
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 9, size=4, instruction_count=100)
    report = _report_of(sim._pending_fault, 0, 1 << 9)
    del report["fault_size"]
    for exit_code in (0, -11):
        run = _run_with_exit(tmp_path, sim._pending_fault, report, exit_code, 1 + 20 * (exit_code != 0))
        assert run.rejected and "fault_size" in run.rejected, run


# -- CORE-4: gem5_args cannot redefine the fault, and the report must match ----

@pytest.mark.parametrize("arg", ["--fault-size=8", "--fault-target=0x1008", "--fault-targ=0x1008",
                                 "--fault-mask=4", "--inject-at-instr=5", "--fault-model",
                                 "--cache-byte=3", "--dram-seed=1",
                                 "--fault-persistence=permanent"])
def test_gem5_args_that_define_the_fault_are_refused(arg):
    from fim.core.gem5_launch import _gem5_args
    with pytest.raises(ValueError, match="HFIM sets from each fault"):
        _gem5_args({"gem5_args": ["--l2-size=256kB", arg]})


def test_other_gem5_args_pass():
    from fim.core.gem5_launch import _gem5_args
    assert _gem5_args({"gem5_args": ["--l2-size=256kB", "--cache-ecc"]}) == (
        "--l2-size=256kB", "--cache-ecc")


def test_a_report_of_another_address_or_size_is_rejected(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0x1000, 1 << 9, size=4, instruction_count=100)
    pending = sim._pending_fault
    moved = _report(tmp_path, pending, 0, 1 << 9, target="mem[0x0000000000001008]")
    assert moved and "0x1008" in moved, moved
    wider = _report(tmp_path, pending, 0, 1 << 9, fault_size=8)
    assert wider and "fault_size 8" in wider, wider
    upper = _report(tmp_path, pending, 0xAB << 32, (0xAB << 32) | 1 << 9)
    assert upper and "beyond" in upper, upper


def test_the_random_fallback_report_must_be_an_aligned_access(tmp_path, stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    sim.inject_memory_fault(0, 1 << 9, size=4, instruction_count=100, random_fallback=True)
    pending = sim._pending_fault
    assert _report(tmp_path, pending, 0, 1 << 9, target="mem[0x0000000000002004]") is None
    odd = _report(tmp_path, pending, 0, 1 << 9, target="mem[0x0000000000002006]")
    assert odd and "aligned" in odd, odd


# -- CORE-5: a bit the QEMU fault model draws honors a narrower bit_width ------

def test_a_direct_qemu_draw_honors_a_narrower_bit_width(tmp_path):
    from fim.core.fault_models import SingleBitFlip

    class Memory:
        data = bytearray(8192)

        def read_memory(self, address, size):
            return bytes(self.data[address:address + size])

        def write_memory(self, address, value, size):
            self.data[address:address + size] = value.to_bytes(size, "little")

    campaign = _memory_campaign(tmp_path, memory_access_size=4, bit_width=8)
    campaign.gdb = Memory()
    bits = {campaign.inject_fault("0x1000", SingleBitFlip(seed=s))[2] for s in range(40)}
    assert bits and max(bits) < 8, sorted(bits)
    # A named bit may still be anywhere in the access.
    assert campaign.inject_fault("0x1000", SingleBitFlip(seed=7), 20)[2] == 20


# -- CORE-6: a random-fallback campaign reloads its own rows ---------------------

def test_a_random_fallback_faultlist_replays(tmp_path):
    drawn = _memory_campaign(tmp_path, "gem5", memory_access_size=4, num_injections=6,
                             memory_random_fallback=True).build_faultlist()
    assert all(f.target_name == "" for f in drawn)
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, drawn)
    replayed = _memory_campaign(tmp_path, "gem5", memory_access_size=4, num_injections=6,
                                memory_random_fallback=True,
                                faultlist_csv=str(csv_path)).build_faultlist()
    assert [f.to_dict() for f in replayed] == [f.to_dict() for f in drawn]


def test_an_empty_address_replays_only_where_the_fallback_is_asked_for(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "", 3)])
    with pytest.raises(CampaignSetupError, match="non-empty"):
        _memory_campaign(tmp_path, "gem5", faultlist_csv=str(csv_path),
                         num_injections=1).build_faultlist()
    row = {"injection_id": "1", "instruction_count": "50", "target_type": "register",
           "target_name": "", "bit_position": "1"}
    with pytest.raises(ValueError, match="missing required column"):
        FaultSpec.from_csv_row(row, 8)


# -- Nits -------------------------------------------------------------------------

def test_multi_bit_count_is_checked_against_the_access():
    from fim.utils.config import ConfigValidationError, validate_config
    config = dict(benchmark="example", seed=1, num_injections=1, timeout=5,
                  fault_target="memory", target_types=["memory"], memory_access_size=1,
                  memory_start=4096, memory_end=8192, fault_model="single_bit_flip",
                  multi_bit_count=10)
    with pytest.raises(ConfigValidationError, match="multi_bit_count=10 exceeds"):
        validate_config(config)


def test_a_register_fault_naming_a_bit_twice_is_not_injected(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    from fim.campaigns.register_campaign import RegisterCampaign
    from fim.core.fault_models import SingleBitFlip
    path = tmp_path / "r.yaml"
    path.write_text(yaml.safe_dump(dict(
        benchmark="example", seed=7, num_injections=1, timeout=5, fault_target="register",
        target_registers=["a0"], fault_model="single_bit_flip", injection_mode="timer", max_instructions=100)))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        campaign = RegisterCampaign(str(path))

    class Regs:
        writes = []

        def read_register(self, name):
            return 0

        def write_register(self, name, value):
            self.writes.append(value)

    campaign.gdb = Regs()
    with pytest.raises(CampaignExecutionError, match="more than once"):
        campaign.inject_fault("a0", SingleBitFlip(seed=7), 3, bit_positions=[3, 3])
    assert not Regs.writes


def test_a_written_value_wider_than_the_fault_is_not_the_fault():
    from fim.core.fault_models import written_fault_error
    assert written_fault_error("bit_flip", 0xAB00, 0xAB00 | 1 << 1, 1 << 1, 8)
    assert written_fault_error("bit_flip", 0x00, 1 << 1, 1 << 1, 8) is None


def test_a_gem5_staging_error_says_infrastructure_failure(stub_gem5_binary):
    sim = _gem5_sim({"fault_target": "memory", "simulator_backend": "gem5"})
    with pytest.raises(ValueError, match="infrastructure failure"):
        sim.inject_memory_fault(0x1000, 1 << 50, size=1, instruction_count=100)


def test_the_random_dram_snippet_of_the_manual_is_a_valid_campaign(tmp_path):
    # docs/manual/fault-targets/memory.md, "Random DRAM word": no range.
    from fim.utils.config import ConfigValidationError, validate_config
    base = dict(benchmark="example", seed=1, num_injections=1, timeout=5,
                fault_target="memory", target_types=["memory"],
                fault_model="single_bit_flip", simulator_backend="gem5")
    validate_config(dict(base, memory_random_fallback=True))
    with pytest.raises(ConfigValidationError, match="memory_start is required"):
        validate_config(base)
    with pytest.raises(ConfigValidationError, match="memory_end is required"):
        validate_config(dict(base, memory_random_fallback=True, memory_start=4096))


# == Round 3 =================================================================

def _memory_config(**extra):
    config = dict(benchmark="example", seed=1, num_injections=1, timeout=5,
                  fault_target="memory", target_types=["memory"],
                  fault_model="single_bit_flip", memory_start=4096, memory_end=8192)
    config.update(extra)
    return config


# -- R2-CORE-1: an explicit bit_width is validated, never clamped --------------

@pytest.mark.parametrize("width,size", [(12, 1), (48, 4), (128, 1), (999, 8)])
def test_an_invalid_bit_width_is_refused_on_a_memory_campaign(tmp_path, width, size):
    from fim.utils.config import ConfigValidationError, load_config, validate_config
    config = _memory_config(bit_width=width, memory_access_size=size)
    with pytest.raises(ConfigValidationError, match=r"bit_width must be one of \[8, 16, 32, 64\]"):
        validate_config(config)
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ConfigValidationError, match="bit_width must be one of"):
        load_config(str(path))


@pytest.mark.parametrize("width,size", [(16, 1), (64, 1), (64, 4)])
def test_a_bit_width_wider_than_a_memory_only_campaigns_access_is_refused(width, size):
    from fim.utils.config import ConfigValidationError, validate_config
    with pytest.raises(ConfigValidationError, match="wider than a memory fault"):
        validate_config(_memory_config(bit_width=width, memory_access_size=size))


def test_a_bit_width_inside_the_access_is_kept_as_written(tmp_path):
    from fim.utils.config import derived_bit_width, load_config, validate_config
    validate_config(_memory_config(bit_width=8, memory_access_size=4))
    assert derived_bit_width(_memory_config(bit_width=8, memory_access_size=4)) == 8
    assert derived_bit_width(_memory_config(memory_access_size=4)) == 32
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(_memory_config(bit_width=16, memory_access_size=2)))
    assert load_config(str(path))["bit_width"] == 16


# -- R2-CORE-2: the per-core slice of a replayed row ---------------------------

@pytest.mark.parametrize("core,address", [(2, "0x1010"), (-1, "0xff8"), (5, "0x1000")])
def test_a_replayed_row_naming_no_hart_of_the_cluster_is_refused(tmp_path, core, address):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", address, 3, target_core=core)])
    campaign = _per_core(tmp_path, csv_path, 4096, 4112)
    with pytest.raises(CampaignSetupError, match=f"target_core {core} is not a hart"):
        campaign.build_faultlist()
    campaign.cpu_harts = [0, 1]                    # a recorded map: no IndexError either
    with pytest.raises(CampaignSetupError, match=f"target_core {core} is not a hart"):
        campaign.build_faultlist()


def test_an_unread_hart_map_keeps_an_explicit_replay_row(tmp_path):
    # OVP: the program publishes fim_cpu_hart, the golden could not read it.
    csv_path = tmp_path / "faults.csv"
    lo = 0x800000e0
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x800000f0", 3, target_core=0)])
    campaign = _per_core(tmp_path, csv_path, lo, lo + 32)
    campaign.cpu_harts, campaign.cpu_harts_unread = None, "short alias"
    fault, = campaign.build_faultlist()
    assert fault.target_name == "0x800000f0"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x80000100", 3, target_core=0)])
    with pytest.raises(CampaignSetupError, match="outside one slice of the target"):
        campaign.build_faultlist()


def test_a_blank_target_core_takes_the_hart_the_run_injects_on(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1008", 3)])     # core 1's slice
    campaign = _memory_campaign(tmp_path, memory_start=4096, memory_end=4112,
                                memory_access_size=4, num_cores=2, target_core=0,
                                memory_per_core=True, faultlist_csv=str(csv_path),
                                num_injections=1)
    with pytest.raises(CampaignSetupError, match="slice of target_core 0"):
        campaign.build_faultlist()
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1004", 3)])
    fault, = campaign.build_faultlist()
    assert fault.target_name == "0x1004" and fault.target_core is None


def test_a_blank_target_core_on_an_unaligned_object_is_refused(tmp_path):
    csv_path = tmp_path / "faults.csv"
    _write_faultlist(csv_path, [FaultSpec(0, 50, "memory", "0x1004", 3)])
    with pytest.raises(CampaignSetupError, match="aligned"):
        _per_core(tmp_path, csv_path, 4097, 4113).build_faultlist()


# -- R2-CORE-3: only gem5 drops the memory range for the random fallback --------

@pytest.mark.parametrize("backend", ["qemu", "hardware", None])
def test_the_random_fallback_needs_a_range_on_a_backend_without_it(backend):
    from fim.utils.config import ConfigValidationError, validate_config
    config = _memory_config(memory_random_fallback=True)
    del config["memory_start"], config["memory_end"]
    if backend:
        config["simulator_backend"] = backend
    with pytest.raises(ConfigValidationError, match="memory_start is required"):
        validate_config(config)
    for gem5 in ("gem5", "gem5-ruby"):
        validate_config(dict(config, simulator_backend=gem5))
