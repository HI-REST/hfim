# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Golden a campaign runs against, decided by the Staleness service.

Every entry point that injects goes through `bind_golden()` before the
first injection: `hfim run`, `python -m fim.scripts.run_campaign`, a
`--inject-index` job and each parallel worker. It asks the service for the Golden whose Input Record matches
this campaign's Inputs and points the campaign at its key directory: the
binding goes into the campaign's RunContext (`campaign.run_context.golden_dir`),
never into the configuration. There is
no fallback to an older Golden: a campaign that has none refuses and says
which Input changed, unless the user passed --allow-stale, and then the
Provenance records the verdict.
"""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from fim.core.artifacts import (CheckpointRefused, EnvelopeRefused, GoldenRefused, InputRecord,
                                PlanRequest)
from fim.core.artifacts.staleness import campaign_machine
from fim.core.artifacts.store import RECORD_FILE, read_record


class GoldenGateError(Exception):
    """The campaign has no Golden (or Checkpoint) it may run against."""


@dataclass
class GoldenBinding:
    golden_dir: Path
    golden_key: str
    build: InputRecord
    golden: Optional[InputRecord]
    checkpoint: Optional[InputRecord] = None
    checkpoint_dir: Optional[Path] = None
    envelope: Optional[InputRecord] = None
    envelope_dir: Optional[Path] = None
    campaign: Optional[InputRecord] = None
    allowed_stale: Optional[str] = None          # the verdict, under --allow-stale
    faultlist: Dict[str, Any] = field(default_factory=dict)

    def provenance(self) -> Dict[str, Any]:
        """What the Provenance keeps: the Records of every Artifact the
        result was made from."""
        out: Dict[str, Any] = {"records": {}}
        for kind in ("build", "golden", "checkpoint", "envelope", "campaign"):
            rec = getattr(self, kind)
            if rec is not None:
                out["records"][kind] = rec.to_dict()
                out[f"{kind}_key"] = rec.key
        out["golden_key"] = self.golden_key
        out["golden_dir"] = str(self.golden_dir)
        if self.allowed_stale:
            out["allowed_stale"] = self.allowed_stale
        if self.faultlist:
            out["faultlist"] = dict(self.faultlist)
        return out


def _faultlist_build_key(csv_path: str) -> Optional[str]:
    """The Build key a faultlist was drawn from: the Provenance written
    beside it by the campaign that produced it."""
    prov = Path(csv_path).resolve().parent / "provenance.json"
    try:
        data = json.loads(prov.read_text())
    except (OSError, ValueError):
        return None
    artifacts = data.get("artifacts") or {}
    return artifacts.get("build_key")


def bind_golden(config_path: str, config: Dict[str, Any], logger=None,
                service=None, allow_stale: bool = False,
                expected_key: Optional[str] = None) -> GoldenBinding:
    """Resolve and check the Golden, Checkpoint and faultlist of a campaign.
    The binding is a Run Fact: the caller keeps it in its RunContext, never
    in the configuration. Raises GoldenGateError on
    a refusal."""
    if service is None:
        from fim.core.artifacts.adapters import service_for
        service = service_for(config_path)
    allow_stale = bool(allow_stale)
    req = PlanRequest(Path(config_path), allow_stale=allow_stale)
    build = service.record("build", req)
    stale_note = None
    try:
        gdir = service.verify_golden(req)
        golden = service.record("golden", req)
    except GoldenRefused as e:
        if not allow_stale:
            raise GoldenGateError(
                f"no Golden for this campaign: {e.verdict.sentence()}. "
                f"`hfim run {config_path}` measures it; --allow-stale runs "
                f"against the closest one and records the difference") from None
        plan = service.plan(PlanRequest(Path(config_path), allow_build=False,
                                        allow_golden=False, allow_stale=True))
        act = plan.action("golden")
        if act is None or not act.allowed_stale or not act.verdict.key:
            raise GoldenGateError(
                f"no Golden for this campaign, and none to run against stale: "
                f"{e.verdict.sentence()}") from None
        lc = service.loader.load(Path(config_path))
        gdir = service.store.golden_dir(lc.benchmark, act.verdict.key)
        golden = service.store.find_golden(lc.benchmark, act.verdict.key)
        stale_note = e.verdict.sentence()
        if logger:
            logger.warning("--allow-stale: running against Golden %s although %s",
                           act.verdict.key, stale_note)
    key = Path(gdir).name

    expected = expected_key
    if expected and expected != key:
        raise GoldenGateError(
            f"this job expects Golden {expected}, but this machine's Golden for "
            f"the campaign's Inputs is {key}: refused before any injection")

    binding = GoldenBinding(golden_dir=Path(gdir), golden_key=key, build=build,
                            golden=golden, allowed_stale=stale_note)

    # Checkpoint: only one whose Record matches is restored.
    try:
        checkpoint = service.record("checkpoint", req)
    except ValueError:
        checkpoint = None
    if checkpoint is not None and stale_note is None:
        lc = service.loader.load(Path(config_path))
        cdir = service.store.checkpoint_dir(lc.benchmark, key, checkpoint.key)
        try:
            service.verify_checkpoint(req, cdir)
        except CheckpointRefused as e:
            raise GoldenGateError(f"Checkpoint refused: {e}. `hfim run {config_path}` "
                                  f"takes a new one") from None
        binding.checkpoint, binding.checkpoint_dir = checkpoint, cdir

    # Stack Envelope: a .stack-live campaign draws from the one measured
    # under this Golden. Under --allow-stale the closest Golden may have
    # none; the campaign then reads an envelope its trace.json still
    # carries (a Golden of core 1.18.0 or older), or refuses.
    try:
        edir = service.verify_envelope(req, key)
    except EnvelopeRefused as e:
        if stale_note is None:
            raise GoldenGateError(f"{e}. `hfim run {config_path}` measures it") from None
        edir = None
    if edir is not None:
        binding.envelope = read_record(Path(edir) / RECORD_FILE)
        binding.envelope_dir = Path(edir)

    # Faultlist replay against another Build.
    from fim.campaigns.fault_plan import fault_plan
    csv = fault_plan(config).faultlist_csv
    if csv:
        recorded = _faultlist_build_key(str(csv))
        binding.faultlist = {"source": str(csv), "build_key": recorded,
                             "current_build_key": build.key}
        if recorded and recorded != build.key:
            if not allow_stale:
                raise GoldenGateError(
                    f"the faultlist {csv} was drawn from Build {recorded}, this "
                    f"campaign runs Build {build.key}: its PCs and hit counts may "
                    f"not exist any more. --allow-stale replays it anyway")
            binding.allowed_stale = (binding.allowed_stale or "") + \
                f" faultlist from Build {recorded}, running Build {build.key}"
        elif not recorded and logger:
            logger.warning("faultlist %s names no Build (no provenance.json beside it); "
                           "replaying it unchecked", csv)

    # On a Server, the Campaign Machine's Neutral entries: recorded beside
    # the settings, never in a key.
    binding.campaign = service.record("campaign", PlanRequest(
        Path(config_path), allow_stale=allow_stale, neutral=campaign_machine()))

    service.hasher.save()
    return binding
