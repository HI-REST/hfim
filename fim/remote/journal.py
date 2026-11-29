# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Submission Journal: what this Local Machine knows of each of its
Submissions, written before the first request that names one.

Port: save(ClientSubmission), load(id), list(server). Adapters: JSON files
under `.hfim/local/submissions/` of the campaign repository, and an
in-memory one for tests.
"""
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

STATES = ("prepared", "submitted", "staged", "preparing", "running",
          "succeeded", "failed", "cancelled")
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


@dataclass
class JournalCampaign:
    campaign_id: str
    config_path: str
    output_dir: str
    state: str = "staged"
    exit_code: Optional[int] = None


@dataclass
class ClientSubmission:
    submission_id: str
    server: str
    command: str
    workspace: str
    snapshot: Dict[str, Any]
    campaigns: List[JournalCampaign]
    state: str = "prepared"
    cursor: Optional[int] = None
    # campaign id -> the manifest hash of the verified, published copy
    fetched: Dict[str, str] = field(default_factory=dict)
    created: str = ""
    body: Dict[str, Any] = field(default_factory=dict)   # the exact POST body, for a resend
    error: str = ""
    transport: str = ""          # the Transport kind this Local Machine used

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ClientSubmission":
        data = dict(data)
        data["campaigns"] = [JournalCampaign(**c) for c in data.get("campaigns", [])]
        return cls(**data)

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL


class SubmissionJournal(Protocol):
    def save(self, sub: ClientSubmission) -> None: ...
    def load(self, submission_id: str) -> ClientSubmission: ...
    def list(self, server: Optional[str] = None) -> List[ClientSubmission]: ...


class JournalError(Exception):
    pass


class FileJournal:
    def __init__(self, root: Path):
        self.dir = Path(root) / ".hfim" / "local" / "submissions"

    def _path(self, sid: str) -> Path:
        if "/" in sid or sid.startswith("."):
            raise JournalError(f"not a Submission Id: {sid!r}")
        return self.dir / f"{sid}.json"

    def save(self, sub: ClientSubmission) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        ignore = self.dir.parent / ".gitignore"
        if not ignore.exists():
            ignore.write_text("*\n")
        fd, tmp = tempfile.mkstemp(prefix=".journal-", dir=str(self.dir))
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(sub.to_dict(), fh, indent=2, sort_keys=True)
            os.replace(tmp, self._path(sub.submission_id))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def load(self, submission_id: str) -> ClientSubmission:
        p = self._path(submission_id)
        try:
            return ClientSubmission.from_dict(json.loads(p.read_text()))
        except FileNotFoundError:
            raise JournalError(f"no Submission {submission_id} in {self.dir}") from None

    def list(self, server: Optional[str] = None) -> List[ClientSubmission]:
        out = []
        for p in sorted(self.dir.glob("*.json")) if self.dir.is_dir() else []:
            try:
                sub = ClientSubmission.from_dict(json.loads(p.read_text()))
            except (ValueError, TypeError):
                continue
            if server is None or sub.server == server:
                out.append(sub)
        return sorted(out, key=lambda s: (s.created, s.submission_id))

    def find(self, ref: Optional[str], latest: bool = False) -> ClientSubmission:
        """By a unique prefix of a Submission Id or a campaign id, or the
        newest with `latest`."""
        subs = self.list()
        if latest or not ref:
            if not subs:
                raise JournalError("no Submission in this repository yet")
            return subs[-1]
        hits = [s for s in subs if s.submission_id.startswith(ref)
                or any(c.campaign_id.startswith(ref) for c in s.campaigns)]
        if not hits:
            raise JournalError(f"no Submission or campaign starts with {ref!r}")
        if len(hits) > 1:
            raise JournalError(f"{ref!r} names {len(hits)} Submissions: "
                               + ", ".join(s.submission_id for s in hits))
        return hits[0]


class MemoryJournal(FileJournal):
    def __init__(self):
        self.items: Dict[str, Dict[str, Any]] = {}
        self.saves: List[str] = []

    def save(self, sub: ClientSubmission) -> None:
        self.items[sub.submission_id] = json.loads(json.dumps(sub.to_dict()))
        self.saves.append(sub.state)

    def load(self, submission_id: str) -> ClientSubmission:
        try:
            return ClientSubmission.from_dict(self.items[submission_id])
        except KeyError:
            raise JournalError(f"no Submission {submission_id}") from None

    def list(self, server: Optional[str] = None) -> List[ClientSubmission]:
        subs = [ClientSubmission.from_dict(v) for v in self.items.values()]
        subs = [s for s in subs if server is None or s.server == server]
        return sorted(subs, key=lambda s: (s.created, s.submission_id))
