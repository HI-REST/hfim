# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Input Fingerprints, Input Records and Record Keys.

An Input Record is the versioned list of Input Fingerprints an Artifact
was made from, plus the Record Key of its Parent Record. The Record Key
is derived from that content alone, so it names the same Artifact on any
machine and under any directory. Version 2 of the format changes only
how ELF Build outputs are fingerprinted (below).
"""
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# Rises when a fingerprint of the same Input changes method, so a Record of
# another version is never compared value by value. A Record of an older
# version is Superseded: `hfim golden list` shows it and `prune` offers it.
# 2: the Golden fingerprints program_elf and firmware by their loaded image
#    (elf-image-v1), not by the whole file. Two builds of the
#    same code that differ only in debug information, .comment or a
#    temporary object name share one Golden.
RECORD_VERSION = 2

# Rises in any release that changes what a Golden records or how it is
# measured. A core release that leaves measurement alone keeps it, so
# Goldens survive ordinary updates. The guard test in
# tests/artifacts/test_invariants.py fails when the measurement
# code changes and this number does not.
# 2: a breakpoint stop goes to the exact address first (run_golden
#    match_breakpoint). With fim_init and fim_exit 2 bytes apart, version 1
#    captured the observables at fim_init and took no Checkpoint.
# 3: a gem5 Golden dumps each observable variable whole, sized by its
#    symbol (st_size), where version 2 took DWARF's size, the element of an
#    array (fibonacci's result[64] was 8 bytes); and it records its wall
#    time, from which timeout: auto scales.
# 4: a QEMU Golden records the stack envelope (stack_sp_min/stack_sp_initial)
#    only from exact sp probes, tagged stack_sp_method "sp-write-probes",
#    taken in an untimed probe run before the Golden for a campaign that
#    needs it (needs_stack_envelope) or with --sp-envelope; version 3 stored
#    the minimum of the few sp values in its trace, which missed almost
#    every frame.
#    Kept at 4 when the envelope moved out of the Golden (core 1.18.1): a
#    Golden's Record no longer names the envelope, the probe pass publishes
#    an Envelope of its own under the Golden (ENVELOPE_VERSION below), and
#    what a Golden of a given key records is unchanged (the probes never
#    ran inside the timed Golden, and a Golden keyed without the envelope
#    never carried one).
# 5: a gem5 Golden records the bytes of each guest output stream
#    (expected_output_streams.json, beside expected_output.txt): the D1
#    UART in simout, and on a package that declares guest_output the SE
#    program's stdout and stderr, whose text is now expected_output.txt
#    where version 4 read an empty simout. An undeclared SE Golden reads
#    gem5's console when the script published no simout. A version 4
#    Golden has no streams to compare a run's with, so it is measured
#    again. The Record names this version, not the core release, so it is
#    what tells a Golden of one measurement from another (created_by only
#    says which core wrote it).
# 6: the ELF parser reads a variable's DW_OP_addr in a 32-bit ELF (four
#    address bytes; it read only the eight of a 64-bit ELF). A Golden of an
#    RV32 program now finds its observable variables in the DWARF, with their
#    types, where version 5 found none; 64-bit ELFs read as before. Every
#    Golden is measured again once.
MEASUREMENT_VERSION = 6

# Only gem5 goldens with configured outputs depend on the state-dump
# decoder. Version 1 predates this fingerprint. Version 2 compares the
# selected variables and named regions and requires their complete bytes.
GEM5_OBSERVABLE_VERSION = 2

# Rises when the stack Envelope (golden/<benchmark>/<golden key>/envelopes/
# <key>/envelope.json, a child of the Golden like a Checkpoint) is measured
# another way. It enters the Envelope's Record, never the Golden's.
# 1: the deepest sp from probes after every sp-lowering instruction, in a
#    run of its own (run_golden._measure_sp_envelope), and __stack_top.
ENVELOPE_VERSION = 1

# The same decision for what an OVP Golden records (fim/core/ovp_simulator.py
# run_golden), kept apart so an OVP-only change supersedes OVP Goldens and
# no other. It enters the OVP simulator fingerprint (adapters/simulator.py);
# the guard test_inv15_ovp pins the measuring code with it.
# 2: fim_init_icount and total_instructions/fim_exit_icount are the
#    coordinates of the first instruction of fim_init/fim_exit (retired + 1),
#    as QEMU's icount plugin counts; version 1 stored the retired counts,
#    so the icount window started and ended one instruction early. A Golden that ends through the test device
#    without stopping at fim_exit records fim_exit_seen false, no
#    fim_exit_icount, and the instructions it executed as its total.
# 3: a protocol-3 package's Golden steps every instruction and records
#    window_hits (executions per pc in [fim_init entry, fim_exit entry)) and
#    the SP envelope stack_sp_min/stack_sp_initial.
# 4: the SP envelope is taken at the stops inside the window only (as the
#    histogram); version 3 took every stop from reset and caught the
#    transient sp of `la sp, __stack_top` before the stack existed.
# 5: with several harts, each hart's own window from the per-hart counts at
#    the window's opening and at the end; a golden without them cannot place
#    a seeded draw, so every OVP Golden is new.
# 6: a Golden of an ELF that publishes fim_cpu_hart records the program's
#    CPU-to-hart map (cpu_harts, read at fim_exit as QEMU's run_golden does),
#    whatever the campaign; memory_per_core is not in the Golden key, so a
#    version-5 Golden of such an ELF (no map) must not be reused for a
#    memory_per_core campaign, and a version-6 one serves both.
OVP_MEASUREMENT_VERSION = 6

# The same decision for what an RTL Golden records (fim/core/rtl_simulator.py
# run_golden). It enters the RTL simulator fingerprint (adapters/simulator.py).
# 1: total_instructions/fim_exit_icount are the cycle of the exit write and
#    fim_init_icount the cycle of the first fetch of fim_init, cycles counted
#    from the first rising edge with resetn high.
# 2: with a package whose testbench takes --read-trace (hfim-sim-rtl 0.3.0),
#    the Golden records the targets it never reads (trace.json
#    rtl.read_trace), and the seeded draw leaves those and the targets dead
#    by parameter (targets.json "dead": "param") out unless the campaign
#    states include_pruned_targets: a campaign of version 1 drew faults that
#    are masked by construction, so its counts are not this one's.
#    hfim 1.21.0 takes the golden's checkpoints beside it (rtl_checkpoints)
#    and may end a bit flip early with the golden's end: every record is the
#    one of a run from reset to the end (1000 of 1000 rows of sum equal), so
#    nothing measured changes and the version stays 2.
# 3: a stuck-at fault (permanent) starts at the window's first cycle, the
#    first fetch of fim_init, and the draw picks only its bit; version 2
#    drew its cycle as a bit flip's, so a stuck-at campaign of version 2
#    measured faults that start anywhere in the window. The Golden records
#    the program's UART output (openC906) as its output. A bit flip's draw
#    and record are unchanged (the reference campaigns are equal row for
#    row).
# 4: three fault families (fim/core/rtl_plan.py): a row's target_type is its
#    family, flop for a state element (the draw of version 3, row for row),
#    register for an ISA register, whose row names xN where version 3 named
#    the state element that holds it, and memory for an access of the
#    testbench's RAM. With a package that writes memory faults
#    (hfim-sim-rtl 0.6.0) the Golden records the lowest sp from fim_init
#    (stack_sp_min, .stack-live) and the RAM words it reads (rtl.ram_trace).
# 5: the cache families cache_l1i and cache_l1d (openC906): with
#    hfim-sim-rtl 0.7.0 the Golden records each cache line's fills and
#    invalidations (rtl.cache_trace) and targets.json lists the design's
#    memories (kind memory), which the flop draw leaves out. A version 4
#    Golden has no line trace, so cache_lines: valid could not draw from it.
#    The rows of the flop, register and memory families are unchanged.
# 6: the openC906 D-cache (hfim-sim-rtl 0.8.0). The package maps the devices
#    strongly ordered and not cacheable (its sysmap patch), which changes the
#    cycles of every openC906 run, the D-cache off included (sum 1702 ->
#    1699, mmult 108325 -> 108322); it reads the observed bytes through the
#    D-cache (a dirty line holds the result of a program that turns it on,
#    which a version 5 Golden read wrongly from the RAM); and the Golden
#    records the MHCR the program runs with (rtl.mhcr), from which a
#    cache_l1d campaign warns, and the D-cache's line layout and dirty bits
#    (rtl.cache_trace l1d), from which cache_lines: valid draws, as for the
#    I-cache. A Golden of a package that reads the RAM is refused when its
#    line trace shows the D-cache on, and a failed layout check refuses
#    cache_lines: valid. A version 5 Golden has neither, so it is measured
#    again. The draw of every family is unchanged for a given Golden
#    (PicoRV32 records are byte for byte 0.7.0's).
# 7: cache_lines: valid draws the (line, cycle) pair uniform over the lines
#    valid at each cycle of the window; version 6 drew the cycle uniform
#    and then a line valid at it, which weighted the cycles with few valid
#    lines more. Its rows are not this version's for the same seed. What
#    the Golden records, cache_lines: all, a replayed faultlist and every
#    other family's rows are unchanged, but the version is in every RTL
#    Golden's key, so a version 6 Golden is measured again (hfim 1.25.2).
# 8: designs of several cores (hfim-sim-rtl 0.9.0, rocket4), chosen by the
#    campaign's board (machines). Their Golden records each core's counts,
#    the cores of fim_init and of the end, the proof of the observed reading
#    (rtl.dcache_check) and, for injection_mode: breakpoint, every arrival of
#    a core at the point in the window (rtl.arrivals, window_hits; the point
#    is in the simulator key, rtl_arrivals), and the program's CPU-to-hart
#    map (cpu_harts); a run ends at the retirement of fim_exit, and is a
#    crash at that of z_fatal_error. The draw gives each fault a core,
#    after its register, bit and cycle. A single-core Golden records what a
#    version 7 one records, and its draw is unchanged (PicoRV32 and
#    openC906 rows are those of 1.25.2); it is measured again only because
#    the version is in its key (hfim 1.26.0).
RTL_MEASUREMENT_VERSION = 8

ABSENT = "absent"
KEY_LENGTH = 16

ARTIFACT_KINDS = ("build", "golden", "checkpoint", "envelope", "campaign")

RECORD_FILE = "input-record.json"


class RecordVersionError(ValueError):
    """A Record written by a core with another record_version."""


def canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def setting_value(value: Any) -> str:
    """A campaign setting as it enters a fingerprint: its canonical JSON."""
    return canonical_json(value).decode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True, order=True)
class InputFingerprint:
    category: str
    name: str
    value: str

    def to_dict(self) -> Dict[str, str]:
        return {"category": self.category, "name": self.name, "value": self.value}


@dataclass(frozen=True)
class Difference:
    category: str
    name: str
    recorded: Optional[str]
    current: Optional[str]

    def __str__(self) -> str:
        if self.recorded is None:
            return f"{self.category} {self.name} is new ({self.current})"
        if self.current is None:
            return f"{self.category} {self.name} is gone (was {self.recorded})"
        return f"{self.category} {self.name} was {self.recorded}, now {self.current}"


@dataclass(eq=False)
class InputRecord:
    artifact_kind: str
    fingerprints: Tuple[InputFingerprint, ...]
    parent_key: Optional[str] = None
    record_version: int = RECORD_VERSION
    # Recorded for the reader, never part of the key.
    neutral: Mapping[str, Any] = field(default_factory=dict)
    created_by: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if self.artifact_kind not in ARTIFACT_KINDS:
            raise ValueError(f"unknown artifact kind: {self.artifact_kind}")
        self.fingerprints = tuple(sorted(set(self.fingerprints)))
        names = [(f.category, f.name) for f in self.fingerprints]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"one Input fingerprinted twice with two values: {dup}")

    def _key_payload(self) -> bytes:
        return canonical_json({
            "fingerprints": [f.to_dict() for f in self.fingerprints],
            "parent_key": self.parent_key,
        })

    @property
    def key_full(self) -> str:
        return sha256_bytes(self._key_payload())

    @property
    def key(self) -> str:
        return self.key_full.split(":", 1)[1][:KEY_LENGTH]

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, InputRecord):
            return NotImplemented
        return (self.fingerprints == other.fingerprints
                and self.parent_key == other.parent_key)

    def __hash__(self) -> int:
        return hash((self.fingerprints, self.parent_key))

    def value_of(self, category: str, name: str) -> Optional[str]:
        for f in self.fingerprints:
            if f.category == category and f.name == name:
                return f.value
        return None

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "record_version": self.record_version,
            "artifact_kind": self.artifact_kind,
            "parent_key": self.parent_key,
            "fingerprints": [f.to_dict() for f in self.fingerprints],
            "record_key_full": self.key_full,
            "created_by": dict(self.created_by),
        }
        if self.neutral:
            d["neutral"] = dict(self.neutral)
        return d

    def to_json(self) -> bytes:
        return canonical_json(self.to_dict())

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "InputRecord":
        version = d.get("record_version")
        if version != RECORD_VERSION:
            raise RecordVersionError(
                f"Input Record version {version!r}; this core reads {RECORD_VERSION}")
        return cls(
            artifact_kind=d["artifact_kind"],
            fingerprints=tuple(InputFingerprint(**f) for f in d["fingerprints"]),
            parent_key=d.get("parent_key"),
            neutral=d.get("neutral") or {},
            created_by=d.get("created_by") or {},
        )

    @classmethod
    def from_json(cls, data: bytes) -> "InputRecord":
        return cls.from_dict(json.loads(data))


def stamp(core_version: str) -> Dict[str, str]:
    """created_by: informational, never compared."""
    return {"hfim_core": core_version,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def differences(recorded: InputRecord, current: InputRecord) -> List[Difference]:
    """The Inputs that differ, in a stable order. The parent key counts as
    one Input, so a Golden of a rebuilt Build names its Build."""
    old = {(f.category, f.name): f.value for f in recorded.fingerprints}
    new = {(f.category, f.name): f.value for f in current.fingerprints}
    out = [Difference(c, n, old.get((c, n)), new.get((c, n)))
           for (c, n) in sorted(set(old) | set(new)) if old.get((c, n)) != new.get((c, n))]
    if recorded.parent_key != current.parent_key:
        out.insert(0, Difference("parent", "record_key", recorded.parent_key,
                                 current.parent_key))
    return out


def fingerprints_from(pairs: Iterable[Tuple[str, str, str]]) -> Tuple[InputFingerprint, ...]:
    return tuple(InputFingerprint(c, n, v) for c, n, v in pairs)


def compare_provenance(a: Mapping[str, Any], b: Mapping[str, Any]) -> Dict[str, List[Difference]]:
    """The Inputs that differ between two Campaign Results, per Artifact
    kind, from the `artifacts` section of their Provenance.
    A kind that one result lacks is listed with no differences."""
    ra = (a.get("artifacts") or a).get("records") or {}
    rb = (b.get("artifacts") or b).get("records") or {}
    out: Dict[str, List[Difference]] = {}
    for kind in sorted(set(ra) | set(rb)):
        if kind not in ra or kind not in rb:
            out[kind] = []
            continue
        diffs = differences(InputRecord.from_dict(ra[kind]), InputRecord.from_dict(rb[kind]))
        if diffs:
            out[kind] = diffs
    return out
