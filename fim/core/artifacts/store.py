# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ArtifactStore: where Artifacts and their Input Records live.

The local filesystem adapter of the Campaign Machine. A
Golden lives in golden/<benchmark>/<record key>/ and is immutable: it is
written into a temporary directory, its Input Record is written last, and
the directory is renamed into place. A reader sees a whole Golden or none,
and nothing here deletes or rewrites a published one. The Build stays in
its build directory; only its Record is new, written beside it.
"""
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from .records import RECORD_FILE, RECORD_VERSION, InputRecord, RecordVersionError

Populate = Callable[[Path], None]


class ArtifactExists(Exception):
    """A published Artifact already has this Record Key."""


class ArtifactStore(Protocol):
    def golden_dir(self, benchmark: str, key: str) -> Path: ...
    def find_golden(self, benchmark: str, key: str) -> Optional[InputRecord]: ...
    def golden_records(self, benchmark: str) -> Dict[str, InputRecord]: ...
    def legacy_goldens(self, benchmark: str) -> List[Path]: ...
    def publish_golden(self, benchmark: str, record: InputRecord, populate: Populate) -> Path: ...
    def checkpoint_dir(self, benchmark: str, golden_key: str, key: str) -> Path: ...
    def find_checkpoint(self, benchmark: str, golden_key: str, key: str) -> Optional[InputRecord]: ...
    def publish_checkpoint(self, benchmark: str, golden_key: str, record: InputRecord,
                           populate: Populate) -> Path: ...
    def envelope_dir(self, benchmark: str, golden_key: str, key: str) -> Path: ...
    def find_envelope(self, benchmark: str, golden_key: str, key: str) -> Optional[InputRecord]: ...
    def publish_envelope(self, benchmark: str, golden_key: str, record: InputRecord,
                         populate: Populate) -> Path: ...
    def build_record(self, build_dir: Path, target: str) -> Optional[InputRecord]: ...
    def publish_build_record(self, build_dir: Path, target: str, record: InputRecord) -> Path: ...


def read_record(path: Path) -> Optional[InputRecord]:
    """The Record at `path`. None when there is none, or when a core with
    another record_version wrote it (that Artifact counts as Legacy)."""
    try:
        return InputRecord.from_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (RecordVersionError, ValueError, KeyError, TypeError):
        return None


def superseded_record(path: Path) -> Optional[Dict[str, Any]]:
    """The Record at `path`, as raw JSON, when a core with an older
    record_version wrote it: a Superseded Artifact. Read to list
    it, never to compare its fingerprints, which may use another method.
    None for a current, newer, missing or unreadable Record."""
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    version = data.get("record_version") if isinstance(data, dict) else None
    if isinstance(version, int) and not isinstance(version, bool) and version < RECORD_VERSION:
        return data
    return None


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class LocalArtifactStore:
    """The filesystem of the Campaign Machine, rooted at the campaign
    repository (`golden/` under it, unless golden_root says otherwise)."""

    def __init__(self, root: Path, golden_root: Optional[Path] = None):
        self.root = Path(root)
        self.golden_root = Path(golden_root) if golden_root else self.root / "golden"

    # -- Golden --------------------------------------------------------------

    def golden_dir(self, benchmark: str, key: str) -> Path:
        return self.golden_root / benchmark / key

    def find_golden(self, benchmark: str, key: str) -> Optional[InputRecord]:
        record = read_record(self.golden_dir(benchmark, key) / RECORD_FILE)
        if record is None or record.artifact_kind != "golden" or record.key != key:
            return None
        return record

    def golden_records(self, benchmark: str) -> Dict[str, InputRecord]:
        base = self.golden_root / benchmark
        out: Dict[str, InputRecord] = {}
        if base.is_dir():
            for d in sorted(base.iterdir()):
                if d.is_dir() and not d.name.startswith("."):
                    rec = self.find_golden(benchmark, d.name)
                    if rec is not None:
                        out[d.name] = rec
        return out

    def legacy_goldens(self, benchmark: str) -> List[Path]:
        """Goldens with no complete Record: the flat golden/<benchmark>/
        layout of older cores, and key-shaped directories whose Record is
        missing or unreadable, Superseded ones included. Listed, never
        chosen."""
        base = self.golden_root / benchmark
        if not base.is_dir():
            return []
        legacy: List[Path] = []
        if any(p.is_file() for p in base.iterdir()):
            legacy.append(base)
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.name.startswith(".") and d.name != "checkpoints":
                if self.find_golden(benchmark, d.name) is None:
                    legacy.append(d)
        return legacy

    def superseded_goldens(self, benchmark: str) -> Dict[str, Dict[str, Any]]:
        """Key directory name -> raw Record, for the Goldens whose Record a
        core with an older record_version wrote. A subset of
        legacy_goldens: never chosen, offered by `hfim golden prune`."""
        base = self.golden_root / benchmark
        out: Dict[str, Dict[str, Any]] = {}
        if base.is_dir():
            for d in sorted(base.iterdir()):
                if d.is_dir() and not d.name.startswith(".") and d.name != "checkpoints":
                    data = superseded_record(d / RECORD_FILE)
                    if data is not None and data.get("artifact_kind") == "golden":
                        out[d.name] = data
        return out

    def publish_golden(self, benchmark: str, record: InputRecord, populate: Populate) -> Path:
        if record.artifact_kind != "golden":
            raise ValueError("publish_golden needs a golden Record")
        return self._publish(self.golden_dir(benchmark, record.key), record, populate)

    # -- Checkpoint ----------------------------------------------------------

    def checkpoint_dir(self, benchmark: str, golden_key: str, key: str) -> Path:
        return self.golden_dir(benchmark, golden_key) / "checkpoints" / key

    def find_checkpoint(self, benchmark: str, golden_key: str, key: str) -> Optional[InputRecord]:
        record = read_record(self.checkpoint_dir(benchmark, golden_key, key) / RECORD_FILE)
        if record is None or record.artifact_kind != "checkpoint" or record.key != key:
            return None
        return record

    def publish_checkpoint(self, benchmark: str, golden_key: str, record: InputRecord,
                           populate: Populate) -> Path:
        if record.artifact_kind != "checkpoint" or record.parent_key != golden_key:
            raise ValueError("a Checkpoint Record must name its Golden as parent")
        if self.find_golden(benchmark, golden_key) is None:
            raise FileNotFoundError(f"no published Golden {benchmark}/{golden_key}")
        return self._publish(self.checkpoint_dir(benchmark, golden_key, record.key),
                             record, populate)

    # -- Envelope ------------------------------------------------------------
    # The stack envelope a .stack-live campaign draws from: a measurement of
    # the Golden's program, published under the Golden like a Checkpoint,
    # so every campaign of one binary shares one Golden.

    def envelope_dir(self, benchmark: str, golden_key: str, key: str) -> Path:
        return self.golden_dir(benchmark, golden_key) / "envelopes" / key

    def find_envelope(self, benchmark: str, golden_key: str, key: str) -> Optional[InputRecord]:
        record = read_record(self.envelope_dir(benchmark, golden_key, key) / RECORD_FILE)
        if record is None or record.artifact_kind != "envelope" or record.key != key:
            return None
        return record

    def publish_envelope(self, benchmark: str, golden_key: str, record: InputRecord,
                         populate: Populate) -> Path:
        if record.artifact_kind != "envelope" or record.parent_key != golden_key:
            raise ValueError("an Envelope Record must name its Golden as parent")
        if self.find_golden(benchmark, golden_key) is None:
            raise FileNotFoundError(f"no published Golden {benchmark}/{golden_key}")
        return self._publish(self.envelope_dir(benchmark, golden_key, record.key),
                             record, populate)

    # -- Build ---------------------------------------------------------------

    @staticmethod
    def build_record_path(build_dir: Path, target: str) -> Path:
        return Path(build_dir) / f"input-record.{target}.json"

    def build_record(self, build_dir: Path, target: str) -> Optional[InputRecord]:
        record = read_record(self.build_record_path(build_dir, target))
        return record if record is not None and record.artifact_kind == "build" else None

    def publish_build_record(self, build_dir: Path, target: str, record: InputRecord) -> Path:
        if record.artifact_kind != "build":
            raise ValueError("publish_build_record needs a build Record")
        path = self.build_record_path(build_dir, target)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(path, record.to_json())
        return path

    # -- shared --------------------------------------------------------------

    @staticmethod
    def _publish(final: Path, record: InputRecord, populate: Populate) -> Path:
        if final.exists():
            raise ArtifactExists(f"{final} is published; Artifacts are never rewritten")
        final.parent.mkdir(parents=True, exist_ok=True)
        tmp = final.parent / f".tmp-{final.name}-{uuid.uuid4().hex[:8]}"
        tmp.mkdir()
        try:
            populate(tmp)
            (tmp / RECORD_FILE).write_bytes(record.to_json())
            try:
                os.rename(tmp, final)
            except OSError:
                if final.exists():
                    raise ArtifactExists(f"{final} was published meanwhile") from None
                raise
        except BaseException:
            # Only the private temporary directory goes; a published
            # Artifact is never touched.
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return final
