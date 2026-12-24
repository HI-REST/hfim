# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A stand-in for hfim-sim-rtl 0.9.0's hfim-rtl-rocket4 in the unit tests
(tests/test_rtl_multicore.py): it answers the command line HFIM gives it
with records shaped as PROTOCOL.md (rocket4) says, from a fixed story of a
run, and simulates nothing. Its argv is appended to $FAKE_ROCKET4_LOG, one
JSON list per run, so a test can read what HFIM asked for.

The story: fim_init is first retired by core 1 at cycle 1000, fim_exit by
core 1 at cycle 6000 (the end). The point given by --arrival-addr is
retired at ARRIVALS (two before fim_init or after the end, which a campaign
leaves out; two cores on cycle 1800). A fault on x2 (sp) is a crash at the
fatal handler, on x10 changes the result (an sdc), on x5 at a cycle after
5000 makes the run reach --max-cycles (a timeout); any other is masked.
"""
import json
import os
import sys

ARRIVALS = [[500, 0], [1200, 0], [1800, 1], [1800, 3], [2600, 2], [3100, 0], [6500, 1]]
CORES = 4
END, INIT = 6000, 1000
RESULT = "9b00000000000000"


def _name(core, n):
    tile = "ldut.tile_prci_domain" + ("" if core == 0 else f"_{core}")
    return f"{tile}.element_reset_domain_rockettile.core.rf_ext.Memory[{31 - n}]"


TARGETS = {_name(k, n): (k, n) for k in range(CORES) for n in range(1, 32)}


def targets():
    return [{"name": _name(k, n), "width": 64, "kind": "flop", "core": k, "arch_reg": f"x{n}"}
            for k in range(CORES) for n in range(1, 32)]


def _opts(argv):
    out, i = {"observe": []}, 0
    while i < len(argv):
        a = argv[i]
        if a in ("--batch", "--dcache-check", "--gprs", "--trace-retire", "--list-targets"):
            out[a[2:]] = True
            i += 1
            continue
        v = argv[i + 1] if i + 1 < len(argv) else ""
        if a == "--observe":
            out["observe"].append(v)
        else:
            out[a[2:]] = v
        i += 2
    return out


def record(o, fault=None):
    observed = {}
    for item in o["observe"]:
        addr, size = item.rsplit(":", 1)
        size = int(size)
        if size == 16:   # fim_cpu_hart: CPU i runs on hart i
            observed[addr] = "".join(int(i).to_bytes(4, "little").hex() for i in range(CORES))
        else:
            observed[addr] = (RESULT + "00" * 8)[:2 * size]
    rec = {"protocol": 1, "status": "completed", "crash_reason": None, "exit_code": 0,
           "cycles": END, "max_cycles": int(o.get("max-cycles", 1000000)),
           "fim_init_cycle": INIT, "mmio_result": None, "fim_init_core": 1, "exit_core": 1,
           "cores": [{"core": k, "instret": 1000 + k, "fim_init_cycle": INIT if k == 1 else None,
                      "fim_init_instret": 400 if k == 1 else None} for k in range(CORES)],
           "uart": "pi\n", "observed": observed, "fault": None}
    if fault is None:
        if "arrival-addr" in o:
            rec["arrivals"] = ARRIVALS
        if o.get("dcache-check"):
            rec["dcache_check"] = {"valid": 3, "clean": 2, "dirty": 1, "equal": 3,
                                   "stored": {"bytes": 8, "equal": 8},
                                   "cores": [{"valid": 1, "clean": 1, "dirty": 0, "equal": 1}] * 4}
        return rec
    target, bit, cycle, model = fault.rsplit(":", 3)
    core, n = TARGETS[target]
    bit, cycle = int(bit), int(cycle)
    before = 0x1000 + n
    rec["fault"] = {"target": target, "bit": bit, "cycle": cycle, "model": model, "width": 64,
                    "core": core, "arch_reg": f"x{n}", "applied": cycle < END,
                    "before": hex(before), "after": hex(before ^ (1 << bit)), "reapplied": 0,
                    "instret": 500 + core, "state_equal_at_end": n not in (2, 10, 5)}
    if n == 2:
        rec.update(status="crash", exit_code=None, cycles=cycle + 40, exit_core=core,
                   crash_reason=f"fatal handler {o.get('crash-addr')} on core {core}")
    elif n == 10:
        rec["observed"] = {k: ("9c" + v[2:]) if v.startswith("9b") else v
                           for k, v in observed.items()}
    elif n == 5 and cycle > 5000:
        rec.update(status="timeout", exit_code=None, cycles=rec["max_cycles"], exit_core=None)
    return rec


def main(argv):
    log = os.environ.get("FAKE_ROCKET4_LOG")
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps(argv) + "\n")
    o = _opts(argv)
    if o.get("list-targets"):
        for t in targets():
            print(json.dumps(t))
        return 0
    if o.get("program") == "-":
        # The docker form's framing is not used by the tests (native form).
        return 2
    if o.get("batch"):
        for line in sys.stdin:
            if line.strip():
                print(json.dumps(record(o, line.strip())), flush=True)
        return 0
    print(json.dumps(record(o, o.get("fault"))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
