# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""StalenessService: the one place that decides whether a Build, a Golden or
a Checkpoint still matches its Inputs.

It reads Inputs through ports (inputs.py) and Artifacts through the store
(store.py), and never builds, measures or injects. Callers act on the
Preparation Plan it returns, and ask it for the Input Record of whatever
they just made, before they publish it.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from fim.core.classifier_view import uses_gem5_state_dump
from fim.core.configuration.groups import grouped
from fim.core.golden_view import declares_nested_array

from .classification import PATH_SETTINGS, Group, classify
from .hashing import ContentHasher
from .inputs import (ENVIRONMENT_INPUTS, BoardDescription, BuildOutputs, BuildRefused,
                     ConfigLoader, Environment, LoadedCampaign, ProgramInputs,
                     SimulatorInstall, SimulatorRefused, ToolchainIdentity)
from .records import (ABSENT, ENVELOPE_VERSION, GEM5_OBSERVABLE_VERSION, MEASUREMENT_VERSION,
                      Difference, InputFingerprint, InputRecord, differences, setting_value, stamp)
from .store import RECORD_FILE, ArtifactStore, read_record

BUILD_OUTPUTS = ("program_elf", "firmware", "boot_image")

# The Build outputs a simulator loads as ELF: the Golden fingerprints their
# loaded image (elf-image-v1), so a rebuild that changes only debug
# information, .comment or a temporary object name keeps the Golden. The
# Boot Image is a disk image and keeps its whole-file hash, as does
# any of these that does not parse as ELF.
ELF_OUTPUTS = frozenset({"program_elf", "firmware"})

# Execution Setup settings that name a file a simulator reads. The path enters
# the Golden as any setting's value; the content enters beside it, so an edit
# to the file measures again. A path that is no file on this machine (one
# inside a simulator image) enters as its path only.
EXECUTION_SETUP_FILES = ("dramsim3_ini", "golden_config", "inject_config", "nvmain_config")

# Neutral settings whose presence, never their value, changes what a Golden
# Run records: with guest_uart_serial the console it keeps is the second UART.
PRESENCE_SETTINGS = ("guest_uart_serial",)

# Provenance entries that are not campaign settings. Recorded under
# `neutral`, never part of a Record Key.
NEUTRAL_PROVENANCE_ENTRIES = frozenset({
    "machine", "submission_id", "snapshot_identity", "core_identity", "transport",
    "server_release",   # the Server Release the Jobs ran on
})

# Set by the Server Infrastructure for the Jobs of a Submission: a JSON
# object with the Neutral entries above. They reach
# the Provenance and the Campaign Record, never a Record Key.
CAMPAIGN_MACHINE_ENV = "HFIM_CAMPAIGN_MACHINE"


def campaign_machine() -> Dict[str, Any]:
    """The Neutral entries of the Campaign Machine this process runs for,
    or {} on a Local Machine (the variable is unset)."""
    import json
    raw = os.environ.get(CAMPAIGN_MACHINE_ENV, "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if k in NEUTRAL_PROVENANCE_ENTRIES}


class GoldenRefused(Exception):
    def __init__(self, verdict: "StalenessVerdict"):
        super().__init__(verdict.sentence())
        self.verdict = verdict


class CheckpointRefused(Exception):
    pass


class EnvelopeRefused(Exception):
    pass


@dataclass
class PlanRequest:
    campaign: Path
    allow_build: bool = True
    allow_golden: bool = True
    allow_stale: bool = False
    neutral: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class StalenessVerdict:
    artifact_kind: str
    status: str                       # fresh, stale, missing, legacy
    key: Optional[str] = None         # the key the request needs, when known
    differences: List[Difference] = field(default_factory=list)
    note: str = ""
    # The existing Artifact the differences were read from, when it is not
    # the one the request needs. A changed Input gives a new key, so the
    # Stale Artifact and the key to measure are two different keys.
    stale_key: Optional[str] = None

    def sentence(self) -> str:
        head = f"{self.artifact_kind}"
        if self.stale_key and self.stale_key != self.key:
            head += f" {self.stale_key}"
        elif self.key:
            head += f" {self.key}"
        if self.status == "fresh":
            return f"{head} matches its Inputs"
        if self.status == "missing":
            text = f"{head} does not exist yet"
        elif self.status == "legacy":
            text = f"{head}: the existing one has no Input Record"
        else:
            text = f"{head} is stale"
            if self.stale_key and self.key and self.stale_key != self.key:
                text += f", this campaign needs {self.artifact_kind} {self.key}"
        if self.differences:
            text += ": " + "; ".join(str(d) for d in self.differences[:5])
            if len(self.differences) > 5:
                text += f" (and {len(self.differences) - 5} more)"
        if self.note:
            text += f" ({self.note})"
        return text


@dataclass
class Action:
    kind: str                         # build, measure_golden, take_checkpoint,
                                      # measure_envelope, reuse, refuse
    artifact_kind: str
    verdict: StalenessVerdict
    adopt: bool = False               # a Legacy Build judged fresh: write its Record
    allowed_stale: bool = False       # reused although Stale, under --allow-stale

    def line(self) -> str:
        what = {"build": "build", "measure_golden": "measure a new Golden",
                "take_checkpoint": "take a new Checkpoint",
                "measure_envelope": "measure the stack Envelope", "reuse": "reuse",
                "refuse": "refuse"}[self.kind]
        extra = " (allowed stale)" if self.allowed_stale else ""
        return f"{what}{extra}: {self.verdict.sentence()}"


@dataclass
class PreparationPlan:
    benchmark: str
    actions: List[Action]
    records: Dict[str, InputRecord] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        return any(a.kind == "refuse" for a in self.actions)

    def action(self, artifact_kind: str) -> Optional[Action]:
        for a in self.actions:
            if a.artifact_kind == artifact_kind:
                return a
        return None

    def key(self, artifact_kind: str) -> Optional[str]:
        rec = self.records.get(artifact_kind)
        return rec.key if rec else None

    def kinds(self) -> List[Tuple[str, str]]:
        return [(a.artifact_kind, a.kind) for a in self.actions]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "benchmark": self.benchmark,
            "actions": [{"artifact": a.artifact_kind, "action": a.kind,
                         "status": a.verdict.status, "key": a.verdict.key,
                         "stale_key": a.verdict.stale_key,
                         "reason": a.verdict.sentence(), "adopt": a.adopt,
                         "allowed_stale": a.allowed_stale} for a in self.actions],
            "keys": {k: r.key for k, r in self.records.items()},
        }


class _Collector:
    """Fingerprints for one Record, and the repository files they read."""

    def __init__(self, hasher: ContentHasher, root: Path):
        self.hasher, self.root = hasher, root
        self.fps: List[InputFingerprint] = []
        self.files: Set[Path] = set()          # Input files (repository)
        self.outputs: Set[Path] = set()        # Build outputs read by the Golden

    def add(self, category: str, name: str, value: str) -> None:
        self.fps.append(InputFingerprint(category, name, value))

    def file(self, category: str, name: str, path: Optional[Path], output: bool = False,
             elf_image: bool = False) -> None:
        if path is None:
            self.add(category, name, ABSENT)
            return
        digest = self.hasher.hash_elf_image(path) if elf_image else self.hasher.hash_file(path)
        self.add(category, name, digest)
        if path.is_file():
            (self.outputs if output else self.files).add(path)

    def tree(self, category: str, root: Path, skip: Tuple[Path, ...] = ()) -> None:
        for rel, (path, digest) in self.hasher.hash_tree(root, self.root, skip_files=skip).items():
            self.add(category, rel, digest)
            self.files.add(path)


class StalenessService:
    def __init__(self, *, loader: ConfigLoader, program: ProgramInputs,
                 toolchain: ToolchainIdentity, outputs: BuildOutputs,
                 simulator: SimulatorInstall, board: BoardDescription,
                 environment: Environment, store: ArtifactStore,
                 hasher: Optional[ContentHasher] = None,
                 measurement_version: int = MEASUREMENT_VERSION,
                 core_version: str = "unknown"):
        self.loader, self.program, self.toolchain = loader, program, toolchain
        self.outputs, self.simulator, self.board = outputs, simulator, board
        self.environment, self.store = environment, store
        self.hasher = hasher or ContentHasher()
        self.measurement_version = measurement_version
        self.core_version = core_version

    # -- Records -------------------------------------------------------------

    def _path(self, lc: LoadedCampaign, value: Any) -> Path:
        p = Path(str(value))
        return p if p.is_absolute() else lc.root / p

    def _env(self, c: _Collector, group: Group) -> None:
        for name, g in ENVIRONMENT_INPUTS.items():
            if g is group:
                c.add("environment", name, self.environment.get(name) or ABSENT)

    def _build(self, lc: LoadedCampaign) -> Tuple[InputRecord, _Collector]:
        c = _Collector(self.hasher, lc.root)
        for root in self.program.benchmark_source(lc):
            c.tree("benchmark_source", root)
        for root in self.program.shared_source(lc):
            c.tree("shared_source", root)
        for fp in self.toolchain.fingerprints(lc):
            c.fps.append(fp)
        command = self.program.build_command(lc)
        c.add("build_command", "command", setting_value(command) if command else ABSENT)
        c.add("build_target", "target", self.program.build_target(lc))
        for key, value, group in grouped(lc.config):
            if value is not None and group is Group.PROGRAM:
                c.add("build_options", key, setting_value(value))
        self._env(c, Group.PROGRAM)
        return InputRecord("build", tuple(c.fps), None), c

    def _setup_file(self, c: _Collector, lc: LoadedCampaign, key: str, value: Any) -> None:
        """The content of a file an Execution Setup setting names. It is an
        Input file of the campaign only inside the repository: one of the
        machine's own (a gem5 checkout) is not the campaign's to send."""
        path = self._path(lc, value)
        if not path.is_file():
            return
        c.add("execution_setup_file", key, self.hasher.hash_file(path))
        if path.resolve().is_relative_to(lc.root.resolve()):
            c.files.add(path)

    def _golden(self, lc: LoadedCampaign, build_key: str) -> Tuple[InputRecord, _Collector]:
        c = _Collector(self.hasher, lc.root)
        files = self.outputs.files(lc)
        for name in BUILD_OUTPUTS:
            c.file("build_output", name, files.get(name), output=True,
                   elf_image=name in ELF_OUTPUTS)
        for key, value, group in grouped(lc.config):
            if (value is not None and key not in PATH_SETTINGS
                    and group is Group.EXECUTION_SETUP):
                c.add("execution_setup", key, setting_value(value))
                if key in EXECUTION_SETUP_FILES:
                    self._setup_file(c, lc, key, value)
            elif key in PRESENCE_SETTINGS and value:
                c.add("execution_setup", key, "on")
        for prop, value in self.board.properties(lc).items():
            if classify(prop, "board") is Group.EXECUTION_SETUP:
                c.add("board", prop, setting_value(value))
        c.fps.append(self.simulator.fingerprint(lc))
        self._env(c, Group.EXECUTION_SETUP)
        c.add("measurement", "measurement_version", str(self.measurement_version))
        if uses_gem5_state_dump(lc.config):
            c.add("measurement", "gem5_observable_version", str(GEM5_OBSERVABLE_VERSION))
        elif declares_nested_array(lc.config):
            # A Golden measured when only the first dimension counted can hold
            # part of the array. gem5 always read all of them.
            c.add("measurement", "array_dimensions", "all")
        # The stack envelope is not part of the Golden: every campaign of one
        # binary shares one Golden, and a .stack-live campaign adds an
        # Envelope under it (_envelope).
        return InputRecord("golden", tuple(c.fps), build_key), c

    def _envelope(self, lc: LoadedCampaign, golden_key: str,
                  force: bool = False) -> Optional[InputRecord]:
        """The Envelope a .stack-live campaign in icount or timer mode draws
        from: the deepest sp of the Golden's program, measured by sp probes
        in a run of its own. None when the campaign needs none (unless
        forced, as `hfim golden --sp-envelope` does)."""
        from fim.campaigns.fault_plan import needs_stack_envelope
        if not force and not needs_stack_envelope(lc.config):
            return None
        fps = (InputFingerprint("measurement", "stack_envelope", "sp-write-probes"),
               InputFingerprint("measurement", "envelope_version", str(ENVELOPE_VERSION)))
        return InputRecord("envelope", fps, golden_key)

    def _checkpoint(self, lc: LoadedCampaign, golden_key: str) -> Optional[InputRecord]:
        # An empty checkpoint_locations (the loader's default) asks for no
        # Checkpoint, so it makes none.
        settings = {k: v for k, v, group in grouped(lc.config)
                    if v not in (None, [], {}, "") and group is Group.CHECKPOINT}
        if not settings:
            return None
        fps = [InputFingerprint("checkpoint", k, setting_value(v)) for k, v in settings.items()]
        fps.append(self.simulator.fingerprint(lc))
        return InputRecord("checkpoint", tuple(fps), golden_key)

    def _campaign(self, lc: LoadedCampaign, golden_key: str, checkpoint_key: Optional[str],
                  neutral: Mapping[str, Any]) -> Tuple[InputRecord, _Collector]:
        unknown = set(neutral) - NEUTRAL_PROVENANCE_ENTRIES
        if unknown:
            raise ValueError(f"not a Neutral Provenance entry: {sorted(unknown)}")
        c = _Collector(self.hasher, lc.root)
        recorded: Dict[str, Any] = {}
        for key, value, group in grouped(lc.config):
            if value is None:
                continue
            if key == "faultlist_csv":
                c.file("faultlist", key, self._path(lc, value))
            elif group is Group.INJECTION_PLAN:
                c.add("injection_plan", key, setting_value(value))
            elif group is Group.NEUTRAL:
                recorded[key] = value
        c.add("checkpoint_key", "record_key", checkpoint_key or ABSENT)
        recorded.update(neutral)
        return InputRecord("campaign", tuple(c.fps), golden_key, neutral=recorded), c

    def _created(self, record: InputRecord) -> InputRecord:
        record.created_by = stamp(self.core_version)
        return record

    def record(self, kind: str, request: PlanRequest) -> InputRecord:
        """The Input Record of `kind` for the request, as its maker
        publishes it. A Golden needs its Build outputs on disk."""
        lc = self.loader.load(Path(request.campaign))
        build, _ = self._build(lc)
        if kind == "build":
            return self._created(build)
        golden, _ = self._golden(lc, build.key)
        if kind == "golden":
            return self._created(golden)
        if kind in ("envelope", "envelope!"):
            envelope = self._envelope(lc, golden.key, force=kind == "envelope!")
            if envelope is None:
                raise ValueError("this campaign draws from no stack envelope")
            return self._created(envelope)
        checkpoint = self._checkpoint(lc, golden.key)
        if kind == "checkpoint":
            if checkpoint is None:
                raise ValueError("this campaign sets no Checkpoint Setting")
            return self._created(checkpoint)
        if kind == "campaign":
            rec, _ = self._campaign(lc, golden.key, checkpoint.key if checkpoint else None,
                                    request.neutral)
            return self._created(rec)
        raise ValueError(f"unknown artifact kind: {kind}")

    def input_files(self, request: PlanRequest) -> List[Path]:
        """Every repository file whose content enters the Records of the
        request, and no Build output."""
        lc = self.loader.load(Path(request.campaign))
        build, bc = self._build(lc)
        golden, gc = self._golden(lc, build.key)
        checkpoint = self._checkpoint(lc, golden.key)
        _, cc = self._campaign(lc, golden.key, checkpoint.key if checkpoint else None, {})
        files = set(bc.files) | set(gc.files) | set(cc.files) | set(lc.sources)
        return sorted(files - gc.outputs)

    # -- Plan ----------------------------------------------------------------

    def _closest(self, current: InputRecord,
                 others: Mapping[str, InputRecord]) -> Optional[Tuple[str, InputRecord]]:
        if not others:
            return None
        cur = set(current.fingerprints)
        return max(others.items(), key=lambda kv: (len(cur & set(kv[1].fingerprints)), kv[0]))

    def plan(self, request: PlanRequest) -> PreparationPlan:
        lc = self.loader.load(Path(request.campaign))
        plan = PreparationPlan(lc.benchmark, [])

        # A Simulator Install that cannot run this campaign refuses before
        # anything is built: a Golden measured on it would be wrong.
        try:
            self.simulator.fingerprint(lc)
        except SimulatorRefused as e:
            plan.actions.append(Action("refuse", "golden",
                                       StalenessVerdict("golden", "missing", note=str(e))))
            return plan

        # Build
        try:
            build, bc = self._build(lc)
        except BuildRefused as e:
            plan.actions.append(Action("refuse", "build",
                                       StalenessVerdict("build", "missing", note=str(e))))
            return plan
        plan.records["build"] = build
        target = self.program.build_target(lc)
        build_dir = self.outputs.build_dir(lc)
        outputs = self.outputs.files(lc)
        elf = outputs.get("program_elf")
        # Built: every output this board declares is on disk. A Boot Image
        # removed after the build means building again, not a Golden over
        # an absent file.
        built = elf is not None and all(p is None or p.is_file() for p in outputs.values())
        stored = self.store.build_record(build_dir, target)
        if stored is not None and built and stored == build:
            plan.actions.append(Action("reuse", "build", StalenessVerdict("build", "fresh", build.key)))
            rebuild = False
        else:
            # A Build with no Record was made by an older core, and nothing
            # says with what: it is built again once. Adopting it would
            # write a Record naming this machine's compiler and SDK, though
            # a changed compiler or SDK leaves every source time alone: an
            # ELF built with the host gcc would run as if XuanTie's gcc had
            # built it.
            if stored is not None and built:
                verdict = StalenessVerdict("build", "stale", build.key, differences(stored, build))
            elif built:
                verdict = StalenessVerdict("build", "legacy", build.key,
                                           note="built by an older core, with no Record of what "
                                                "built it; it is built again once")
            else:
                verdict = StalenessVerdict("build", "missing", build.key)
            if request.allow_build:
                plan.actions.append(Action("build", "build", verdict))
                rebuild = True
            elif request.allow_stale and built:
                plan.actions.append(Action("reuse", "build", verdict, allowed_stale=True))
                rebuild = False
            else:
                plan.actions.append(Action("refuse", "build", verdict))
                return plan

        # Golden
        if rebuild:
            verdict = StalenessVerdict("golden", "missing", note="it follows the new Build")
            plan.actions.append(Action("measure_golden" if request.allow_golden else "refuse",
                                       "golden", verdict))
            if self._checkpoint(lc, "pending") is not None and request.allow_golden:
                plan.actions.append(Action("take_checkpoint", "checkpoint", StalenessVerdict(
                    "checkpoint", "missing", note="it follows the new Golden")))
            if self._envelope(lc, "pending") is not None and request.allow_golden:
                plan.actions.append(Action("measure_envelope", "envelope", StalenessVerdict(
                    "envelope", "missing", note="it follows the new Golden")))
            return plan
        golden, _ = self._golden(lc, build.key)
        plan.records["golden"] = golden
        found = self.store.find_golden(lc.benchmark, golden.key)
        if found is not None:
            plan.actions.append(Action("reuse", "golden", StalenessVerdict("golden", "fresh", golden.key)))
        else:
            others = self.store.golden_records(lc.benchmark)
            legacy = self.store.legacy_goldens(lc.benchmark)
            closest = self._closest(golden, others)
            if closest:
                verdict = StalenessVerdict("golden", "stale", golden.key,
                                           differences(closest[1], golden),
                                           stale_key=closest[0])
            elif legacy:
                verdict = StalenessVerdict("golden", "legacy", golden.key,
                                           note=f"{legacy[0]} is never reused; a keyed Golden is measured")
            else:
                verdict = StalenessVerdict("golden", "missing", golden.key)
            if request.allow_golden:
                plan.actions.append(Action("measure_golden", "golden", verdict))
            elif request.allow_stale and closest:
                plan.actions.append(Action("reuse", "golden", StalenessVerdict(
                    "golden", "stale", closest[0], verdict.differences), allowed_stale=True))
                return plan
            else:
                plan.actions.append(Action("refuse", "golden", verdict))
                return plan

        # Checkpoint
        checkpoint = self._checkpoint(lc, golden.key)
        if checkpoint is not None:
            plan.records["checkpoint"] = checkpoint
            if found is not None and self.store.find_checkpoint(lc.benchmark, golden.key, checkpoint.key):
                plan.actions.append(Action("reuse", "checkpoint",
                                           StalenessVerdict("checkpoint", "fresh", checkpoint.key)))
            else:
                plan.actions.append(Action("take_checkpoint", "checkpoint",
                                           StalenessVerdict("checkpoint", "missing", checkpoint.key)))

        # Envelope
        envelope = self._envelope(lc, golden.key)
        if envelope is not None:
            plan.records["envelope"] = envelope
            if found is not None and self.store.find_envelope(lc.benchmark, golden.key, envelope.key):
                plan.actions.append(Action("reuse", "envelope",
                                           StalenessVerdict("envelope", "fresh", envelope.key)))
            elif request.allow_golden:
                plan.actions.append(Action("measure_envelope", "envelope",
                                           StalenessVerdict("envelope", "missing", envelope.key)))
            else:
                plan.actions.append(Action("refuse", "envelope",
                                           StalenessVerdict("envelope", "missing", envelope.key)))
        return plan

    # -- Convenience calls ---------------------------------------------------

    def golden_dir(self, request: PlanRequest) -> Path:
        lc = self.loader.load(Path(request.campaign))
        build, _ = self._build(lc)
        golden, _ = self._golden(lc, build.key)
        return self.store.golden_dir(lc.benchmark, golden.key)

    def verify_golden(self, request: PlanRequest) -> Path:
        """The Golden directory a campaign may start against. Raises
        GoldenRefused, with the differing Inputs, when there is none."""
        lc = self.loader.load(Path(request.campaign))
        build, _ = self._build(lc)
        golden, _ = self._golden(lc, build.key)
        if self.store.find_golden(lc.benchmark, golden.key) is None:
            closest = self._closest(golden, self.store.golden_records(lc.benchmark))
            diffs = differences(closest[1], golden) if closest else []
            raise GoldenRefused(StalenessVerdict(
                "golden", "stale" if closest else "missing", golden.key, diffs,
                stale_key=closest[0] if closest else None))
        return self.store.golden_dir(lc.benchmark, golden.key)

    def verify_envelope(self, request: PlanRequest, golden_key: str) -> Optional[Path]:
        """The Envelope directory of a campaign that draws from the stack
        envelope of Golden `golden_key`; None when it draws from none.
        Raises EnvelopeRefused when it was not measured."""
        lc = self.loader.load(Path(request.campaign))
        envelope = self._envelope(lc, golden_key)
        if envelope is None:
            return None
        if self.store.find_envelope(lc.benchmark, golden_key, envelope.key) is None:
            raise EnvelopeRefused(
                f"Golden {golden_key} has no stack Envelope {envelope.key} (the sp "
                f"probe pass of a .stack-live campaign)")
        return self.store.envelope_dir(lc.benchmark, golden_key, envelope.key)

    def verify_checkpoint(self, request: PlanRequest, checkpoint_dir: Path) -> InputRecord:
        """A Checkpoint is restored only into a campaign whose Golden and
        Checkpoint Settings and Simulator Install match its Record."""
        recorded = read_record(Path(checkpoint_dir) / RECORD_FILE)
        if recorded is None or recorded.artifact_kind != "checkpoint":
            raise CheckpointRefused(f"{checkpoint_dir} has no Checkpoint Record "
                                    f"(sealed by an older core, or not a Checkpoint)")
        lc = self.loader.load(Path(request.campaign))
        build, _ = self._build(lc)
        golden, _ = self._golden(lc, build.key)
        current = self._checkpoint(lc, golden.key)
        if recorded.parent_key != golden.key:
            raise CheckpointRefused(
                f"the Checkpoint belongs to Golden {recorded.parent_key}, "
                f"this campaign runs against Golden {golden.key}")
        if current is None or recorded != current:
            diffs = differences(recorded, current) if current else []
            raise CheckpointRefused("the Checkpoint is stale: " +
                                    "; ".join(str(d) for d in diffs))
        return recorded
