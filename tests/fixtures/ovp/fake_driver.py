#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""A stand-in for hfim-ovp-driver that speaks protocol v5 (PROTOCOL.md in hfim-sim-ovp).

Offline tests run the OVP controller against it instead of the licensed
OVP runtime. Its READY record is the one the real driver prints with the
licensed runtime (op=3.22.0, RV64GC). What the "program" does is a scenario, a JSON file
named by HFIM_OVP_FAKE_SCENARIO:

  golden_count     instructions from reset to fim_exit (default 1200)
  init_count       instructions from reset to fim_init (default 40)
  original         register value at the stop (default 0x80000000_00000001)
  outcome          after the write: "exit", "test_device", "trap", "budget", "stop",
                   "error", "hang_host" (never answers), "no_land"
  exit_code        fim_exit's argument for "exit" (default 0)
  corrupt_on_bits  list of bits whose flip changes the observed bytes (SDC)
  readback_xor     value XORed into the readback (a failed write)
  written_value_xor  value XORed into what the driver writes and reports as
                   both value and readback (consistent, but not what was sent)
  written_id/written_reg  what WRITTEN claims instead of the staged id/reg
  no_done          exit 0 after END/OBS without DONE
  exit_after_done  exit status after DONE (default 0)
  stop_skew        added to the stop count (a missed breakpoint)
  bare_end_token   an END whose first word has no "=" (a protocol error)
  golden_outcome   how a golden ends: "exit" (at fim_exit, default) or "test_device"
  stop_reason/sr   the END fields of outcome "stop" (default RD_ABORT, 0x10);
                   the text may hold spaces, as the model's string does
  protocol         the READY protocol number (default 4; 1 omits target fields)
  window_hits      the golden histogram {"0x<pc>": n} (--window-hits), and the
                   breakpoint landing rule: a (pc, hit) lands iff hit < n
  sp_min           the golden END sp_min with --stack-range (default none)
  sp               sp at a stop (default 0x80004060)
  bytes_hart       with --harts > 1, a deferred address: the BYTES hart (default the staged
                   hart; "absent" omits it, as 0.6.8 did)
  sp_by_hart       with --harts > 1, a deferred address: each hart's sp ({hart: sp}); the
                   stopping hart's is reported, with sp_hart
  stop_count       count at a breakpoint stop (default golden_count // 2)
  rewrites         with persist=1: the values (hex) the program writes to the
                   target after the fault, one REWRITE each
  echo             with persist=1: each driver write is reported once more as
                   a REWRITE of the value written (the watchpoint re-triggered)
  echo_same_count  as echo, with no instruction retired since the write (the
                   form a real echo of the driver's own write would take)
  watch_loop       with persist=1: end as watch_loop after the first REWRITE
  mem_bytes        the bytes of a memory word at the stop, hex in target order
                   (default 8877665544332211, the memory witness's src)
  written_bytes_xor  hex XORed (bytewise) into what a memory WRITTEN reports
                   as both bytes and readback
  record_argv      file to append the command line to
  stop_hart        with --harts > 1: the hart whose execution stops the run
                   (default: the hart written)
  written_hart     with --harts > 1: the hart WRITTEN claims (default: staged)
  hart_counts      with --harts > 1: the per-hart counts at the stop (list)
  time_slice       with --harts > 1: the READY time_slice (default: --time-slice)
  summed_count     with --harts > 1: the STOPPED count (default: the sum of the counts)
  init_counts      with --harts > 1: the per-hart counts on the init EVENT
  window_visits    with --window-hits: {pc: [hart, ..]}, the visit order field
  end_counts       with --harts > 1: the per-hart counts on END

The observable bytes are 8 bytes of 0x11 per --observe, with byte 0
changed when the flipped bit is in corrupt_on_bits; observe_bytes {name:
hex} gives an observable its own bytes (padded with 0x11 to its size);
observe_fail [name, ..] makes those reads fail (OBS ok=0).
"""
import json
import os
import sys
import time


def emit(_tag, **fields):
    rest = " ".join(f"{k}={v}" for k, v in fields.items())
    sys.stdout.write(f"@hfim {_tag} {rest}".rstrip() + "\n")
    sys.stdout.flush()


def args(argv):
    out = {"observe": []}
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--list-registers":
            out["list"] = True
            i += 1
            continue
        v = argv[i + 1]
        if a == "--observe":
            out["observe"].append(v)
        else:
            out[a.lstrip("-")] = v
        i += 2
    return out


def _rewrites(sc, f, mem, count, size):
    """The REWRITE exchange of a permanent fault (protocol 4). Returns the
    END counters, or None when it ended the run itself."""
    stops = reapplied = kept = 0
    queue = [(v, True) for v in sc.get("rewrites", [])]
    n_count = count
    while queue:
        v, advance = queue.pop(0)
        v = int(str(v), 16)
        if advance:
            n_count += 3
        stops += 1
        if mem:
            emit("REWRITE", id=f["id"], target="mem", addr=f["addr"], size=size, n=stops,
                 count=n_count, pc="0x80000120", bytes=v.to_bytes(size, "little").hex())
        else:
            emit("REWRITE", id=f["id"], target="reg", reg=f["reg"], n=stops, count=n_count,
                 pc="0x80000120", value=f"0x{v:016x}")
        if sc.get("watch_loop"):
            # Take the host's answer first, as a driver waiting on it does:
            # ending before it left the host writing into a closed pipe
            # (BrokenPipeError) when the driver exited first.
            sys.stdin.readline()
            emit("END", reason="watch_loop", count=n_count, pc="0x80000120", init_seen=1,
                 init_count=0, fault=1, landed=1, injected=1, watch_count=n_count,
                 watch_stops=stops, reapplied=0, kept=0)
            emit("DONE")
            return None
        reply = sys.stdin.readline().strip()
        if reply == "KEEP":
            kept += 1
            continue
        if mem:
            wrote = reply.split("bytes=")[1]
            emit("REWRITTEN", id=f["id"], target="mem", addr=f["addr"], size=size, n=stops,
                 bytes=wrote, readback=wrote)
            echo = int.from_bytes(bytes.fromhex(wrote), "little")
        else:
            wrote = int(reply.split("value=")[1], 0)
            emit("REWRITTEN", id=f["id"], target="reg", reg=f["reg"], n=stops,
                 value=f"0x{wrote:016x}", readback=f"0x{wrote:016x}")
            echo = wrote
        if sys.stdin.readline().strip() != "RESUME":
            return None
        reapplied += 1
        if sc.get("echo"):
            queue.insert(0, (f"{echo:x}", True))
        if sc.get("echo_same_count"):         # the driver's own write, no instruction retired
            queue.insert(0, (f"{echo:x}", False))
    return {"watch_stops": stops, "reapplied": reapplied, "kept": kept}


def main():
    sc_path = os.environ.get("HFIM_OVP_FAKE_SCENARIO")
    sc = json.load(open(sc_path)) if sc_path else {}
    a = args(sys.argv)
    if sc.get("record_argv"):
        with open(sc["record_argv"], "a") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
    print("CpuManagerMulti (64-Bit) veng.20240610.0 Open Virtual Platform simulator")
    if sc.get("platform_error"):
        # What the licensed runtime prints when it cannot build the platform
        # (for example a program it cannot load), then exits 1 before READY.
        print(sc["platform_error"])
        print("Error (OP_FIP) Failed to build platform 'hfim'")
        return 1
    nh = int(a.get("harts", 1))
    hart_info = {}
    if nh > 1:
        hart_info = {"hart_names": ",".join(f"cpu_hart{h}" for h in range(nh)),
                     "start_pcs": ",".join(["0x80000000"] * nh),
                     "mhartids": ",".join(str(h) for h in range(nh)),
                     "time_slice": sc.get("time_slice", a.get("time-slice", "0.001"))}
    emit("READY", protocol=sc.get("protocol", 5), op="3.22.0", variant=a.get("variant", "RV64GC"),
         model="riscv.ovpworld.org/processor/riscv/1.0", variant_reported="RV64GC",
         harts=nh, **hart_info)
    if a.get("list"):
        emit("REGS", names="zero,ra,sp,gp,tp,t0,t1,t2,s0,s1,a0,a1,a2,a3,a4,a5,a6,a7")
        emit("DONE")
        return 0

    golden = int(sc.get("golden_count", 1200))
    init = int(sc.get("init_count", 40))
    budget = int(a.get("budget", 0) or 0)
    console = a.get("console")
    cmd = sys.stdin.readline().strip()
    flipped = None
    persist_counts = {}
    landed = injected = 0
    outcome = sc.get("golden_outcome", "exit")   # a golden: "exit" or "test_device"
    if cmd.startswith("FAULT "):
        f = dict(p.split("=", 1) for p in cmd.split()[1:])
        bp = "pc" in f
        outcome = sc.get("outcome", "exit")
        harts = {}
        if "hart" in f:
            counts = sc.get("hart_counts") or [100 + 10 * h for h in range(nh)]
            if not bp and not sc.get("hart_counts"):
                counts[int(f["hart"])] = int(f["coord"]) - 1 + int(sc.get("stop_skew", 0))
            harts = {"hart": f["hart"], "stop_hart": sc.get("stop_hart", f["hart"]),
                     "counts": ",".join(str(c) for c in counts)}
        if bp:
            hits = sc.get("window_hits")
            where = {"pc_target": f["pc"], "hit": f["hit"]}
            lands = hits is None or int(f["hit"]) < int(hits.get(f"0x{int(f['pc'], 16):x}", 0))
            coord = int(sc.get("stop_count", golden // 2)) + 1 if lands else golden + 10**6
            stop_pc = f["pc"]
        else:
            coord = int(f["coord"])
            where = {"coord": coord}
            stop_pc = "0x80000100"
        if outcome == "no_land":
            coord = golden + 10**6
            outcome = "exit"
        if coord - 1 <= golden:          # N-1 retired, up to the entry of fim_exit
            landed = 1
            count = coord - 1 + int(sc.get("stop_skew", 0))
            if harts:
                # protocol 5: count is the harts' sum (or summed_count, to test a mismatch)
                parts = str(harts["counts"]).split(",")
                count = int(sc["summed_count"]) if "summed_count" in sc else sum(
                    int(c) for c in parts if c.lstrip("-").isdigit())
            proto = int(sc.get("protocol", 4))
            sp = sc.get("sp", "0x80004060")
            spf = {"sp": sp} if proto >= 3 else {}
            mem = f.get("target") == "mem"
            if mem and f["addr"] == "deferred":
                size = int(f["size"])
                if harts:
                    # From 0.6.8: the stopping hart's sp, sp_hart names it
                    stop = int(harts["stop_hart"])
                    sp = (sc.get("sp_by_hart") or {}).get(str(stop), sp)
                    spf = {"sp": sp, "sp_hart": stop}
                emit("STOPPED", id=f["id"], target="mem", addr="deferred", size=size, **where,
                     **harts, count=count, pc=stop_pc, **spf, init_seen=1)
                reply = sys.stdin.readline().strip()
                if reply.startswith("ABORT"):
                    emit("END", reason="aborted", count=count, pc=stop_pc, init_seen=1,
                         init_count=init, fault=1, landed=1, injected=0)
                    emit("DONE")
                    return 0
                f["addr"] = reply.split("addr=")[1]
                before = bytes.fromhex(sc.get("mem_bytes", "8877665544332211"))[:size]
                original = int.from_bytes(before, "little")
                hb = {}
                if harts:
                    # 0.6.9: the staged hart (bytes_hart: "absent" omits it, as 0.6.8 did,
                    # or names another hart)
                    bh = sc.get("bytes_hart", harts["hart"])
                    hb = {} if bh == "absent" else {"hart": bh}
                emit("BYTES", id=f["id"], target="mem", addr=f["addr"], size=size, **hb,
                     bytes=before.hex())
            elif mem:
                size = int(f["size"])
                before = bytes.fromhex(sc.get("mem_bytes", "8877665544332211"))[:size]
                original = int.from_bytes(before, "little")
                emit("STOPPED", id=f["id"], target="mem", addr=f["addr"], size=size,
                     **where, **harts, count=count, pc=stop_pc, **spf, bytes=before.hex(),
                     init_seen=1 if count >= init else 0)
            else:
                original = int(str(sc.get("original", "0x8000000000000001")), 0)
                extra = {"target": "reg"} if proto >= 2 else {}
                emit("STOPPED", id=f["id"], **extra, reg=f["reg"], **where, **harts, count=count,
                     pc=stop_pc, **spf, original=f"0x{original:016x}",
                     init_seen=1 if count >= init or bp else 0)
            reply = sys.stdin.readline().strip()
            if reply.startswith("ABORT"):
                emit("END", reason="aborted", count=count, pc="0x80000100",
                     init_seen=int(count >= init), init_count=init if count >= init else 0,
                     fault=1, landed=1, injected=0)
                emit("DONE")
                return 0
            if mem:
                sent = bytes.fromhex(reply.split("bytes=")[1])
                x = bytes.fromhex(sc.get("written_bytes_xor", "00" * size))
                wrote = bytes(b ^ k for b, k in zip(sent, x))
                back = bytes(b ^ k for b, k in zip(
                    wrote, bytes.fromhex(sc.get("readback_bytes_xor", "00" * size))))
                wh = {"hart": sc.get("written_hart", f["hart"])} if "hart" in f else {}
                emit("WRITTEN", id=sc.get("written_id", f["id"]), target="mem",
                     addr=sc.get("written_addr", f["addr"]), size=size, **wh,
                     bytes=wrote.hex(), readback=back.hex())
                value = int.from_bytes(wrote, "little")
            else:
                value = int(reply.split("value=")[1], 0)
                # A driver that writes something else than it was sent, and
                # reports that value consistently (value == readback != sent).
                value ^= int(str(sc.get("written_value_xor", 0)), 0)
                readback = value ^ int(str(sc.get("readback_xor", 0)), 0)
                extra = {"target": "reg"} if proto >= 2 else {}
                wh = {"hart": sc.get("written_hart", f["hart"])} if "hart" in f else {}
                emit("WRITTEN", id=sc.get("written_id", f["id"]), **extra,
                     reg=sc.get("written_reg", f["reg"]), **wh,
                     value=f"0x{value:016x}", readback=f"0x{readback:016x}")
            if sys.stdin.readline().strip() != "RESUME":
                emit("END", reason="aborted", count=count, pc="0x80000100", init_seen=1,
                     init_count=init, fault=1, landed=1, injected=0)
                emit("DONE")
                return 0
            injected = 1
            diff = original ^ value
            flipped = diff.bit_length() - 1 if diff else None
            if f.get("persist") == "1":
                persist_counts = _rewrites(sc, f, mem, count, size if mem else 8)
                if persist_counts is None:
                    return 0
    elif cmd != "GOLDEN":
        emit("ERROR", what="bad_command", detail=cmd.replace(" ", "_"))
        return 3

    if outcome == "hang_host":
        time.sleep(3600)
    if outcome == "error":
        emit("ERROR", what="reg_read", detail="mcause")
        return 3
    multi_init = {}
    if nh > 1:
        ic = sc.get("init_counts") or [init] + [100000] * (nh - 1)
        multi_init = {"hart": 0, "counts": ",".join(str(c) for c in ic)}
    emit("EVENT", kind="init", count=init, pc="0x80000034", **multi_init)
    stepped = {}
    if a.get("window-hits") and cmd == "GOLDEN":
        with open(a["window-hits"], "w") as fh:
            visits = sc.get("window_visits") or {}
            for pc, n in (sc.get("window_hits") or {}).items():
                v = f" v={','.join(str(h) for h in visits[pc])}" if pc in visits else ""
                fh.write(f"{pc} {n}{v}\n")
        stepped = {"stepped": 1, "sp_min": sc.get("sp_min", "none") if a.get("stack-range")
                   else "none"}
    if console:
        with open(console, "w") as fh:
            fh.write(sc.get("console", ""))
    if sc.get("bare_end_token"):        # a word with no "=" before any field
        sys.stdout.write("@hfim END oops reason=exit\n")
        sys.stdout.flush()
    if outcome == "budget":
        emit("END", reason="budget", count=budget, pc="0x80000120", init_seen=1, init_count=init,
             fault=int(cmd != "GOLDEN"), landed=landed, injected=injected)
    elif outcome == "trap":
        emit("END", reason="trap", count=golden // 2, pc="0x0", init_seen=1, init_count=init,
             fault=1, landed=landed, injected=injected, mcause="0x5", mepc="0x80000110",
             mtval="0xdeadbeef")
    elif outcome == "test_device":     # ends through the test device, no fim_exit stop
        emit("END", reason="test_device", count=golden, pc="0x80000090", init_seen=1,
             init_count=init, fault=int(cmd != "GOLDEN"), landed=landed, injected=injected,
             exit_code=int(sc.get("exit_code", 0)), raw="0x5555", **stepped)
    elif outcome == "stop":
        emit("END", reason="stop", count=golden // 2, pc="0x80000110", init_seen=1,
             init_count=init, fault=1, landed=landed, injected=injected,
             stop_reason=sc.get("stop_reason", "RD_ABORT"), sr=sc.get("sr", "0x10"))
    else:
        multi = ({"exit_hart": 0, "counts": ",".join(str(c) for c in sc.get(
            "end_counts") or [600] * nh)} if nh > 1 else {})
        emit("END", reason="exit", count=golden, pc="0x80000054", init_seen=1, init_count=init,
             fault=int(cmd != "GOLDEN"), landed=landed, injected=injected,
             exit_code=int(sc.get("exit_code", 0)), **stepped, **persist_counts, **multi)
    corrupt = flipped is not None and flipped in sc.get("corrupt_on_bits", [])
    for spec in a["observe"]:
        name, addr, size = spec.split(":")
        if name in (sc.get("observe_fail") or []):
            emit("OBS", name=name, addr=addr, size=size, ok=0, bytes="-")
            continue
        given = (sc.get("observe_bytes") or {}).get(name)
        data = bytearray(bytes.fromhex(given)[:int(size)].ljust(int(size), b"\x11")
                         if given else [0x11] * int(size))
        if corrupt and data:
            data[0] = 0x99
        emit("OBS", name=name, addr=addr, size=size, ok=1, bytes=data.hex() or "-")
    if sc.get("no_done"):
        return 0                       # END and OBS, then gone without DONE
    emit("DONE")
    return int(sc.get("exit_after_done", 0))


if __name__ == "__main__":
    sys.exit(main())
