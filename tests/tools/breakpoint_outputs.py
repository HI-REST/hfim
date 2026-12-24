# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The outputs of a QEMU breakpoint campaign with inject_at_symbol, without
running QEMU: its faultlist.json entries (FaultlistBuilder), the columns of
its injections.csv (InjectionResult as the QEMU loop stamps it, empty
columns pruned) and of its report.tsv, on one hart and on four.

    python -I tests/tools/breakpoint_outputs.py <tree> [key=value ...]

prints them as JSON for the hfim tree <tree> (on sys.path first), so the
same function gives the reference of another release:
tests/fixtures/qemu-1.25.1/breakpoint_outputs.json is its output on
fbfa426 (v1.25.1). The 1.26.0 _record_arrival is stood in for by an arrival
left on the campaign, which a campaign that does not opt in must not write.
"""
import json
import logging
import os
import sys
import tempfile


def outputs(extra=None):
    from fim.analysis.consolidate import _write_report_tsv, prune_empty_columns
    from fim.campaigns.base_campaign import BaseCampaign, InjectionResult
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    from fim.utils.prng import SeededPRNG

    class _C:
        pass

    out = {}
    for cores in (1, 4):
        cfg = {"benchmark": "b", "seed": 7, "num_injections": 4,
               "fault_model": "single_bit_flip", "target_types": ["register"],
               "target_registers": ["x10"], "timeout": 10, "injection_mode": "breakpoint",
               "inject_at_symbol": "work_step", "num_cores": cores, **(extra or {})}
        c = _C()
        c.config, c.prng, c.logger = cfg, SeededPRNG(7), logging.getLogger("t")
        c.window_hits, c._target_type = {0x80000100: 5}, "register"
        b = FaultlistBuilder(campaign=c, select_point=lambda: 0x80000100,
                             select_target=lambda: ("register", "x10"),
                             backend_bit_width_cap=lambda t: None)
        specs = b.generate()
        rows = []
        for spec in specs:
            r = InjectionResult(injection_id=spec.index + 1,
                                instruction_count=spec.instruction_count,
                                target_type="register", target_name="x10", original_value=0,
                                faulty_value=8, bit_position=spec.bit_position,
                                hit_instance=spec.hit_instance)
            r.outcome = "masked"
            if hasattr(r, "inject_symbol"):
                r.inject_symbol = getattr(spec, "inject_symbol", None)
            if cores > 1:
                h = _C()
                h.config, h._spec_target_core = cfg, spec.target_core
                h._last_actual_pc = h._last_target_pc = 0x80000100
                h._last_arrival = (1, "1")
                h.campaign_spec = BaseCampaign.campaign_spec.fget(h)
                BaseCampaign._stamp_target_core(h, r)
            rows.append(r.to_dict())
        d = tempfile.mkdtemp()
        _write_report_tsv(d, rows, {"masked": len(rows)}, cfg, "x")
        with open(os.path.join(d, "report.tsv")) as fh:
            tsv = fh.readline().rstrip("\n").split("\t")
        out[f"cores{cores}"] = {"faultlist": [s.to_dict() for s in specs],
                                "injections_columns": prune_empty_columns(list(rows[0]), rows),
                                "report_columns": tsv}
    return out


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    extra = dict(a.split("=", 1) for a in sys.argv[2:])
    print(json.dumps(outputs(extra), indent=1, sort_keys=True))
