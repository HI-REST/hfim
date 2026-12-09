# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Artifact Staleness: Input Records for every Build, Golden and Checkpoint,
and the one service that decides when they must be made again.

Terms: CONTEXT.md at the repository root. Every Input Fingerprint in hfim
is computed here.
"""
from .classification import Group, classify, unclassified
from .hashing import ContentHasher
from .inputs import BuildRefused, ENVIRONMENT_INPUTS, LoadedCampaign, ToolchainRefused
from .records import (MEASUREMENT_VERSION, RECORD_FILE, RECORD_VERSION, InputFingerprint,
                      InputRecord)
from .staleness import (CheckpointRefused, EnvelopeRefused, GoldenRefused, PlanRequest,
                        PreparationPlan, StalenessService, StalenessVerdict)
from .store import ArtifactExists, LocalArtifactStore

__all__ = [
    "ArtifactExists", "BuildRefused", "CheckpointRefused", "ContentHasher", "ENVIRONMENT_INPUTS",
    "EnvelopeRefused", "GoldenRefused", "Group", "InputFingerprint", "InputRecord", "LoadedCampaign",
    "LocalArtifactStore", "MEASUREMENT_VERSION", "PlanRequest", "PreparationPlan",
    "RECORD_FILE", "RECORD_VERSION", "StalenessService", "StalenessVerdict",
    "ToolchainRefused", "classify", "unclassified",
]
